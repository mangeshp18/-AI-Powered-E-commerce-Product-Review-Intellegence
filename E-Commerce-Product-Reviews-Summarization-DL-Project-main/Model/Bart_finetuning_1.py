"""
finetune_bart_reviews_simple.py

Simple, GPU-friendly Hugging Face fine-tuning script for your product-review -> summary dataset.

What it does (high level)
-------------------------
1) Loads all .json / .jsonl files from a directory where each file follows the schema
   (based on your sample):
       {
         "product": "...",
         "cleaned_reviews": [ {"cleaned_comment": "..."}, ... ],
         "summary": "..."     # your real files will have this
       }

2) Joins all cleaned_comment strings into one input string per product (joined by "\n").
3) Uses the `summary` field as the target text.
4) Fine-tunes `facebook/bart-large-cnn` (or another seq2seq model) with the Trainer API.

Design goals / trade-offs
------------------------
- Minimal and explicit: easy to read and modify.
- GPU-friendly: supports --fp16, gradient accumulation, and adjustable batch sizes.
- Small dependency list: transformers, datasets, evaluate, torch.

Usage
-----
pip install --upgrade torch transformers datasets evaluate rouge_score accelerate

python finetune_bart_reviews_simple.py \
    --data_dir ./data \
    --output_dir ./outputs/bart-simple \
    --model_name facebook/bart-large-cnn \
    --num_train_epochs 3 \
    --per_device_train_batch_size 2 \
    --max_source_length 1024 \
    --max_target_length 128 \
    --fp16

Notes
-----
- If your GPU is 16GB+ you can try batch size 4 or 8; otherwise keep it small and use
  gradient accumulation to emulate larger batch sizes.
- For very long collections of reviews you may need to shorten source length or
  pre-select reviews.

"""

import os
import json
import glob
import logging
import argparse
from pathlib import Path
from typing import List, Dict
import torch

import numpy as np
from datasets import Dataset
import evaluate

from transformers import (
    AutoTokenizer,
    AutoModelForSeq2SeqLM,
    Seq2SeqTrainer,
    Seq2SeqTrainingArguments,
    DataCollatorForSeq2Seq,
)

# ----------------------------
# STEP 1: Arguments & logging
# ----------------------------
# Explanation: parse CLI arguments so you can tweak hyperparams without changing code.

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def parse_args():
    parser = argparse.ArgumentParser(description="Fine-tune BART on product reviews -> summary")

    # IO
    parser.add_argument("--data_dir", type=str,default=r"D:\CDAC\1. PG DBDA\project cdac\Model Fine Tuning\input-data-review-summary-pair", help="Directory with .json/.jsonl product files")
    parser.add_argument("--output_dir", type=str,default=r"D:\CDAC\1. PG DBDA\project cdac\Model Fine Tuning\model-finetune-output", help="Directory to save model/checkpoints")
    parser.add_argument("--model_name", type=str, default="facebook/bart-large-cnn", help="Pretrained seq2seq model")

    # training
    parser.add_argument("--num_train_epochs", type=int, default=3)
    parser.add_argument("--per_device_train_batch_size", type=int, default=2)
    parser.add_argument("--per_device_eval_batch_size", type=int, default=4)
    parser.add_argument("--learning_rate", type=float, default=5e-5)
    parser.add_argument("--weight_decay", type=float, default=0.01)
    parser.add_argument("--gradient_accumulation_steps", type=int, default=1)
    parser.add_argument("--fp16", action="store_true",default=True, help="Enable FP16 training (mixed precision)")

    # tokenization
    parser.add_argument("--max_source_length", type=int, default=1024, help="Max tokens for input (reviews)")
    parser.add_argument("--max_target_length", type=int, default=128, help="Max tokens for target (summary)") # base was 128
    parser.add_argument("--generation_num_beams", type=int, default=4)

    # splits & reproducibility
    parser.add_argument("--test_size", type=float, default=0.05)
    parser.add_argument("--validation_size", type=float, default=0.1)
    parser.add_argument("--seed", type=int, default=42)

    # logging / saving
    parser.add_argument("--logging_steps", type=int, default=100)
    parser.add_argument("--save_total_limit", type=int, default=3)

    return parser.parse_args()


# ----------------------------
# STEP 2: Data loading & normalization
# ----------------------------
# Explanation: read each file, extract cleaned_comment texts, join them into a single
# input string, and take `summary` as target. Skip files missing a non-empty summary.


def load_products_as_records(data_dir: str) -> List[Dict[str, str]]:
    p = Path(data_dir)
    files = list(p.glob("*.json")) + list(p.glob("*.jsonl"))
    records = []
    skipped = 0

    for f in files:
        try:
            with open(f, "r", encoding="utf-8") as fh:
                raw = fh.read().strip()
                if not raw:
                    continue

                # JSONL: try line-by-line parse
                if f.suffix == ".jsonl":
                    for line in raw.splitlines():
                        if not line.strip():
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            logger.warning(f"Bad JSON line in {f}; skipping line")
                            continue
                        rec = _product_obj_to_record(obj)
                        if rec is None:
                            skipped += 1
                        else:
                            records.append(rec)
                else:
                    data = json.loads(raw)
                    # either a list of product objects or a single product object
                    if isinstance(data, list):
                        for obj in data:
                            rec = _product_obj_to_record(obj)
                            if rec is None:
                                skipped += 1
                            else:
                                records.append(rec)
                    elif isinstance(data, dict):
                        rec = _product_obj_to_record(data)
                        if rec is None:
                            skipped += 1
                        else:
                            records.append(rec)
                    else:
                        logger.warning(f"Unexpected JSON structure in {f}")
        except Exception as e:
            logger.warning(f"Failed to read {f}: {e}")

    logger.info(f"Loaded {len(records)} records. Skipped {skipped} items missing summaries or malformed.")
    return records


def _product_obj_to_record(obj: Dict) -> Dict[str, str]:
    # Look for cleaned review list under possible keys
    reviews_val = None
    # for k in ("cleaned_reviews", "reviews", "review_list", "cleaned_comment_list"):
    for k in ("cleaned_reviews", "review_list"):
        if k in obj:
            reviews_val = obj[k]
            break
        # try case-insensitive keys
        for realk in obj.keys():
            if isinstance(realk, str) and realk.lower() == k.lower():
                reviews_val = obj[realk]
                break
        if reviews_val is not None:
            break

    # summary
    summary_val = None
    # for k in ("summary", "product_summary", "final_summary"):
    for k in ("summary",):
        if k in obj and obj[k] not in (None, ""):
            summary_val = obj[k]
            break
        for realk in obj.keys():
            if isinstance(realk, str) and realk.lower() == k.lower() and obj[realk] not in (None, ""):
                summary_val = obj[realk]
                break
        if summary_val is not None:
            break

    if summary_val is None:
        return None

    # extract cleaned_comment texts
    texts = []
    if isinstance(reviews_val, list):
        for item in reviews_val:
            if isinstance(item, dict):
                # common key name in your sample
                txt = item.get("cleaned_comment") or item.get("cleaned_text") or item.get("comment")
                if txt:
                    texts.append(str(txt).strip())
            elif isinstance(item, str):
                texts.append(item.strip())
    elif isinstance(reviews_val, str):
        texts.append(reviews_val.strip())

    joined = "\n".join([t for t in texts if t])

    # if there are no review texts, still allow but input will be empty
    return {"reviews": joined, "summary": str(summary_val).strip()}


# ----------------------------
# STEP 3: Prepare datasets & tokenization
# ----------------------------
# Explanation: build a Hugging Face Dataset, split into train/val/test, and tokenize.


def prepare_dataset(records: List[Dict[str, str]], tokenizer, args):
    assert len(records) > 0, "No records found; check your data files and summary fields."

    ds = Dataset.from_list(records)

    # split into train + (val+test)
    split1 = ds.train_test_split(test_size=args.test_size + args.validation_size, seed=args.seed)
    rest = split1["test"]

    val_ds = None
    test_ds = rest
    if args.validation_size > 0:
        val_relative = args.validation_size / (args.test_size + args.validation_size)
        rest_split = rest.train_test_split(test_size=val_relative, seed=args.seed)
        test_ds = rest_split["test"]
        val_ds = rest_split["train"]

    train_ds = split1["train"]

    logger.info(f"Train: {len(train_ds)}, Val: {len(val_ds) if val_ds else 0}, Test: {len(test_ds)}")

    def preprocess(examples):
        inputs = examples["reviews"]
        targets = examples["summary"]
        model_inputs = tokenizer(inputs, max_length=args.max_source_length, truncation=True)
        # Tokenize targets
        with tokenizer.as_target_tokenizer():
            labels = tokenizer(targets, max_length=args.max_target_length, truncation=True)
        model_inputs["labels"] = labels["input_ids"]
        return model_inputs

    tokenized_train = train_ds.map(preprocess, batched=True, remove_columns=train_ds.column_names)
    tokenized_test = test_ds.map(preprocess, batched=True, remove_columns=test_ds.column_names)
    tokenized_val = tokenized_train.select(range(0)) if val_ds is None else val_ds.map(preprocess, batched=True, remove_columns=val_ds.column_names)

    return tokenized_train, tokenized_val, tokenized_test


# ----------------------------
# STEP 4: Metrics (ROUGE) and helpers
# ----------------------------
# Explanation: we'll decode generated tokens and compute ROUGE scores during evaluation.

rouge = evaluate.load("rouge")


def postprocess_text(preds, labels):
    preds = [p.strip() for p in preds]
    labels = [l.strip() for l in labels]
    return preds, labels


def compute_metrics(eval_preds, tokenizer):
    preds, labels = eval_preds
    if isinstance(preds, tuple):
        preds = preds[0]
    decoded_preds = tokenizer.batch_decode(preds, skip_special_tokens=True)
    labels = np.where(labels != -100, labels, tokenizer.pad_token_id)
    decoded_labels = tokenizer.batch_decode(labels, skip_special_tokens=True)
    decoded_preds, decoded_labels = postprocess_text(decoded_preds, decoded_labels)
    result = rouge.compute(predictions=decoded_preds, references=decoded_labels, use_stemmer=True)
    result = {k: round(v * 100, 4) for k, v in result.items()}
    prediction_lens = [np.count_nonzero(tokenizer.encode(p)) for p in decoded_preds]
    result["gen_len"] = float(np.mean(prediction_lens))
    return result


# ----------------------------
# STEP 5: Training orchestration
# ----------------------------
# Explanation: loads model/tokenizer, prepares data collator & trainer, runs training, evaluates and
# saves the final model and tokenizer.


def main():
    args = parse_args()
    os.makedirs(args.output_dir, exist_ok=True)

    # load data
    records = load_products_as_records(args.data_dir)
    if len(records) == 0:
        logger.error("No usable records found. Exiting.")
        return

    # tokenizer & model
    logger.info(f"Loading model and tokenizer: {args.model_name}")
    tokenizer = AutoTokenizer.from_pretrained(args.model_name)
    model = AutoModelForSeq2SeqLM.from_pretrained(args.model_name)

    # dataset + tokenization
    tokenized_train, tokenized_val, tokenized_test = prepare_dataset(records, tokenizer, args)

    # data collator
    data_collator = DataCollatorForSeq2Seq(tokenizer, model=model, label_pad_token_id=-100)

    # training args
    training_args = Seq2SeqTrainingArguments(
        output_dir=args.output_dir,
        eval_strategy="epoch",
        learning_rate=args.learning_rate,
        per_device_train_batch_size=args.per_device_train_batch_size,
        per_device_eval_batch_size=args.per_device_eval_batch_size,
        weight_decay=args.weight_decay,
        save_total_limit=args.save_total_limit,
        num_train_epochs=args.num_train_epochs,
        predict_with_generate=True,
        fp16=args.fp16,
        logging_dir=os.path.join(args.output_dir, "logs"),
        logging_steps=args.logging_steps,
        save_strategy="epoch",
        load_best_model_at_end=True,
        metric_for_best_model="rougeL",
        greater_is_better=True,
        gradient_accumulation_steps=args.gradient_accumulation_steps,
    )

    trainer = Seq2SeqTrainer(
        model=model,
        args=training_args,
        train_dataset=tokenized_train,
        eval_dataset=tokenized_val if len(tokenized_val) > 0 else tokenized_test,
        tokenizer=tokenizer,
        data_collator=data_collator,
        compute_metrics=lambda eval_preds: compute_metrics(eval_preds, tokenizer),
    )

    # train
    logger.info("Starting training")
    trainer.train()

    # final evaluation
    logger.info("Evaluating on test set")
    test_results = trainer.predict(tokenized_test)
    metrics = compute_metrics((test_results.predictions, test_results.label_ids), tokenizer)
    logger.info(f"Test metrics: {metrics}")

    # save
    logger.info(f"Saving model to {args.output_dir}")
    trainer.save_model(args.output_dir)
    tokenizer.save_pretrained(args.output_dir)

    # print sample generations
    n = min(5, len(tokenized_test))
    logger.info("Sample generated summaries:\n")
    for i in range(n):
        ex = tokenized_test[i]
        input_ids = ex["input_ids"]

        input_tensor = torch.tensor([input_ids]).to(model.device)
        generated_ids = model.generate(
        input_tensor,
        max_length=args.max_target_length,
        num_beams=args.generation_num_beams,
        early_stopping=True,
)
        pred = tokenizer.decode(generated_ids[0], skip_special_tokens=True)
        ref = tokenizer.decode(ex["labels"], skip_special_tokens=True)
        inp = tokenizer.decode(input_ids, skip_special_tokens=True)
        logger.info(f"--- Example {i+1} ---")
        logger.info(f"INPUT (truncated): {inp[:400]}\n")
        logger.info(f"PRED: {pred}\n")
        logger.info(f"REF : {ref}\n")


if __name__ == "__main__":
    main()
