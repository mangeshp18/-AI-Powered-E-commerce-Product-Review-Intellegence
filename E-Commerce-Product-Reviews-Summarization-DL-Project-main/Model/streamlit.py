
import html
import random
from pathlib import Path

import streamlit as st
import torch
from transformers import BartForConditionalGeneration, BartTokenizer

from prediction_reviews_cleaning import preprocess_reviews
from scrapping import scrape_review


# --------------------------------------------------
# PAGE CONFIGURATION
# --------------------------------------------------

st.set_page_config(
    page_title="Product Review Summarizer",
    page_icon="🛍️",
    layout="wide",
    initial_sidebar_state="expanded",
)


# --------------------------------------------------
# MODEL PATH
# --------------------------------------------------

# The trained model folder must be beside this file.
# Expected structure:
#
# Model/
#   streamlit.py
#   tuned_model_files/
#       config.json
#       pytorch_model.bin OR model.safetensors
#       tokenizer files...
#
# If your actual model folder has another name,
# change "tuned_model_files" below to that folder name.

MODEL_DIR = Path(__file__).resolve().parent / "tuned_model_files"


# --------------------------------------------------
# CUSTOM CSS
# --------------------------------------------------

st.markdown(
    """
    <style>
    .main-header {
        font-size: 2.5rem;
        color: #1f77b4;
        text-align: center;
        margin-bottom: 2rem;
        font-weight: bold;
    }

    .product-card {
        padding: 1.5rem;
        border-radius: 10px;
        margin: 1rem 0;
        text-align: center;
        background-color: #111827;
        color: white;
    }

    .summary-card {
        padding: 1.5rem;
        border-radius: 10px;
        margin: 1rem 0;
        background-color: #111827;
        color: white;
        line-height: 1.7;
    }

    .stButton > button {
        width: 100%;
        background-color: #1f77b4;
        color: white;
        border: none;
        padding: 0.75rem;
        border-radius: 5px;
        font-size: 1.1rem;
        font-weight: bold;
    }
    </style>
    """,
    unsafe_allow_html=True,
)


# --------------------------------------------------
# SESSION STATE
# --------------------------------------------------

if "model_loaded" not in st.session_state:
    st.session_state.model_loaded = False

if "model" not in st.session_state:
    st.session_state.model = None

if "tokenizer" not in st.session_state:
    st.session_state.tokenizer = None

if "device" not in st.session_state:
    st.session_state.device = None


# --------------------------------------------------
# LOAD MODEL
# --------------------------------------------------

@st.cache_resource
def load_model():
    """Load the fine-tuned BART model and tokenizer."""

    try:
        if not MODEL_DIR.exists():
            st.error(
                f"Model folder not found: {MODEL_DIR}"
            )
            st.info(
                "Upload the trained model folder named "
                "'tuned_model_files' beside streamlit.py."
            )
            return None, None, None

        config_file = MODEL_DIR / "config.json"

        if not config_file.exists():
            st.error(
                "config.json was not found inside the model folder."
            )
            st.info(
                "Please upload the complete trained model "
                "and tokenizer files."
            )
            return None, None, None

        tokenizer = BartTokenizer.from_pretrained(
            str(MODEL_DIR),
            local_files_only=True,
        )

        model = BartForConditionalGeneration.from_pretrained(
            str(MODEL_DIR),
            local_files_only=True,
        )

        device = torch.device(
            "cuda" if torch.cuda.is_available() else "cpu"
        )

        model.to(device)
        model.eval()

        return model, tokenizer, device

    except Exception as error:
        st.error(f"Error loading model: {error}")
        return None, None, None


# --------------------------------------------------
# SPLIT REVIEWS INTO CHUNKS
# --------------------------------------------------

def block_reviews(reviews, tokenizer, max_tokens=900):
    """Divide reviews into token-sized blocks."""

    chunks = []
    current_chunk = []
    current_token_count = 0

    for review in reviews:

        if not review or not review.strip():
            continue

        review_token_count = len(
            tokenizer.encode(
                review,
                add_special_tokens=False,
            )
        )

        if (
            current_chunk
            and current_token_count + review_token_count
            > max_tokens
        ):
            chunks.append(" ".join(current_chunk))

            current_chunk = [review]
            current_token_count = review_token_count

        else:
            current_chunk.append(review)
            current_token_count += review_token_count

    if current_chunk:
        chunks.append(" ".join(current_chunk))

    return chunks


# --------------------------------------------------
# GENERATE SUMMARY
# --------------------------------------------------

def chunk_and_summarize(
    combined_reviews,
    model,
    tokenizer,
    device,
):
    """Generate a summary from review chunks."""

    if not combined_reviews:
        return "No valid reviews were available to summarize."

    summaries = []

    random.shuffle(combined_reviews)

    progress_bar = st.progress(0)
    status_text = st.empty()

    for index, batch in enumerate(combined_reviews):

        status_text.text(
            f"Processing chunk {index + 1} "
            f"of {len(combined_reviews)}..."
        )

        progress_bar.progress(
            (index + 1) / len(combined_reviews)
        )

        inputs = tokenizer(
            batch,
            return_tensors="pt",
            max_length=1024,
            truncation=True,
            padding=True,
        )

        inputs = {
            key: value.to(device)
            for key, value in inputs.items()
        }

        with torch.no_grad():

            summary_ids = model.generate(
                input_ids=inputs["input_ids"],
                attention_mask=inputs["attention_mask"],
                max_new_tokens=150,
                min_length=40,
                length_penalty=1.0,
                num_beams=4,
                eos_token_id=tokenizer.eos_token_id,
                early_stopping=True,
            )

        summary = tokenizer.decode(
            summary_ids[0],
            skip_special_tokens=True,
        )

        summaries.append(summary)

    combined_summary = " ".join(summaries)

    # Summarize the combined summaries if they are long.
    if len(combined_summary.split()) > 250:

        status_text.text(
            "Generating final summary..."
        )

        final_inputs = tokenizer(
            combined_summary,
            return_tensors="pt",
            max_length=1024,
            truncation=True,
            padding=True,
        )

        final_inputs = {
            key: value.to(device)
            for key, value in final_inputs.items()
        }

        with torch.no_grad():

            final_summary_ids = model.generate(
                input_ids=final_inputs["input_ids"],
                attention_mask=final_inputs["attention_mask"],
                max_new_tokens=200,
                min_length=50,
                length_penalty=1.2,
                num_beams=4,
                eos_token_id=tokenizer.eos_token_id,
                early_stopping=True,
            )

        final_result = tokenizer.decode(
            final_summary_ids[0],
            skip_special_tokens=True,
        )

    else:
        final_result = combined_summary

    if torch.cuda.is_available():
        torch.cuda.empty_cache()

    progress_bar.empty()
    status_text.empty()

    return final_result


# --------------------------------------------------
# MAIN APPLICATION
# --------------------------------------------------

def main():

    st.markdown(
        '<h1 class="main-header">'
        '🛍️ Product Review Summarizer'
        '</h1>',
        unsafe_allow_html=True,
    )

    # Sidebar
    with st.sidebar:

        st.header("📊 App Information")

        st.info(
            "Get an AI-generated summary of product "
            "reviews from Flipkart using a fine-tuned "
            "BART model."
        )

        st.header("⚙️ Model Status")

        if not st.session_state.model_loaded:

            if st.button("🔄 Load Model"):

                with st.spinner(
                    "Loading trained BART model..."
                ):

                    model, tokenizer, device = load_model()

                    if model is not None:

                        st.session_state.model = model
                        st.session_state.tokenizer = tokenizer
                        st.session_state.device = device
                        st.session_state.model_loaded = True

                        st.success(
                            "Model loaded successfully!"
                        )

                        st.rerun()

                    else:
                        st.error("Failed to load model.")

        else:
            st.success(
                "Model is loaded and ready!"
            )

    # Main input area
    col1, col2, col3 = st.columns([1, 2, 1])

    with col2:

        st.markdown("### Enter Product Name")

        product_query = st.text_input(
            "Product name",
            placeholder=(
                "e.g., iPhone 15, Samsung Galaxy S24"
            ),
            label_visibility="collapsed",
        )

        analyze_button = st.button(
            "🔍 Analyze Reviews",
            disabled=not st.session_state.model_loaded,
        )

    # Analyze button
    if analyze_button:

        if not product_query.strip():

            st.warning(
                "Please enter a product name."
            )
            return

        try:

            # Step 1: Scrape reviews
            with st.spinner(
                "🔍 Scraping reviews from Flipkart..."
            ):

                scrapped_data = scrape_review(
                    product_query.strip()
                )

            if not scrapped_data:

                st.error(
                    "Review scraping failed. "
                    "Please try another product."
                )
                return

            # Step 2: Clean reviews
            with st.spinner(
                "🧹 Cleaning and preprocessing reviews..."
            ):

                cleaned_data = preprocess_reviews(
                    scrapped_data
                )

            cleaned_reviews = [
                review.get("cleaned_comment", "").strip()
                for review in cleaned_data.get(
                    "cleaned_reviews", []
                )
                if review.get(
                    "cleaned_comment", ""
                ).strip()
            ]

            if not cleaned_reviews:

                st.error(
                    "No valid reviews were found "
                    "after cleaning."
                )
                return

            # Product information
            st.markdown("---")
            st.markdown("## 📱 Product Information")

            product_name = html.escape(
                str(
                    cleaned_data.get(
                        "product",
                        product_query,
                    )
                )
            )

            st.markdown(
                f"""
                <div class="product-card">
                    <h3>🎯 {product_name}</h3>
                </div>
                """,
                unsafe_allow_html=True,
            )

            # Metrics
            col1, col2, col3 = st.columns(3)

            with col1:
                st.metric(
                    "⭐ Overall Rating",
                    cleaned_data.get(
                        "overall_rating",
                        "N/A",
                    ),
                )

            with col2:
                st.metric(
                    "📊 Total Ratings",
                    cleaned_data.get(
                        "total_ratings_count",
                        "N/A",
                    ),
                )

            with col3:
                st.metric(
                    "📝 Reviews Scraped",
                    cleaned_data.get(
                        "total_initial_review_count",
                        len(cleaned_reviews),
                    ),
                )

            # Step 3: Generate summary
            with st.spinner(
                "🤖 Generating AI summary..."
            ):

                review_blocks = block_reviews(
                    cleaned_reviews,
                    st.session_state.tokenizer,
                )

                final_summary = chunk_and_summarize(
                    review_blocks,
                    st.session_state.model,
                    st.session_state.tokenizer,
                    st.session_state.device,
                )

            # Display summary
            st.markdown("---")
            st.markdown(
                f"""
                <div class="summary-card">
                    <h2>📋 AI-Generated Summary</h2>
                    <h4>🎯 Review Summary</h4>
                    <p>{html.escape(final_summary)}</p>
                </div>
                """,
                unsafe_allow_html=True,
            )

            # Additional information
            with st.expander(
                "📊 View Additional Details"
            ):

                st.json(
                    {
                        "product": cleaned_data.get(
                            "product",
                            "Unknown",
                        ),
                        "total_initial_review_count":
                            cleaned_data.get(
                                "total_initial_review_count",
                                0,
                            ),
                        "overall_rating":
                            cleaned_data.get(
                                "overall_rating",
                                0,
                            ),
                        "total_ratings_count":
                            cleaned_data.get(
                                "total_ratings_count",
                                0,
                            ),
                        "summary_length":
                            len(final_summary.split()),
                        "chunks_processed":
                            len(review_blocks),
                    }
                )

            st.success(
                "✅ Analysis completed successfully!"
            )

        except Exception as error:

            st.error(
                f"An error occurred: {error}"
            )

            st.info(
                "Please check the app logs and "
                "try again."
            )


# --------------------------------------------------
# RUN APP
# --------------------------------------------------

if __name__ == "__main__":
    main()
