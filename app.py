"""Streamlit chat interface for the Airport Investment Intelligence Agent.

Run:  streamlit run app.py

The chat (LLM) layer needs ANTHROPIC_API_KEY. The data tools and deterministic
engine run without it -- use scripts/tests or the sidebar inspector to exercise
them key-free.
"""
from __future__ import annotations

import logging
import os

import streamlit as st

logging.basicConfig(
    level=os.getenv("AIA_LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("aia.app")

try:
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # dotenv optional
    pass

from agent import Agent, LLMNotConfigured

st.set_page_config(page_title="Airport Investment Intelligence Agent", page_icon="🛫", layout="wide")

st.title("🛫 Airport Investment Intelligence Agent")
st.caption(
    "Deterministic investment decisions • LLM explanations only • live OpenSky + "
    "OurAirports data. Recommendations come from rules in `engine/config.yaml`, "
    "never from Claude."
)

# Clickable example prompts (rendered as buttons in the sidebar). Clicking one
# submits it to the chat exactly as if the user had typed it.
EXAMPLE_PROMPTS = [
    "Which airports in New England are strong candidates for terminal expansion?",
    "Compare LAX and SNA congestion levels.",
    "What percentage of flights from ANC are long-haul?",
    "What is the unmet flight demand at SFO and why?",
]

# --- Sidebar ----------------------------------------------------------------
with st.sidebar:
    st.header("About")
    st.markdown(
        "- **Engine** classifies airports: Invest / Consider / Monitor / "
        "Low Priority / Insufficient Data.\n"
        "- **LLM** only understands intent, picks tools, and explains results.\n"
        "- Metrics with no live public API (delays, load factor, FAA forecast) are "
        "shown as **data gaps**, never guessed."
    )
    st.divider()
    key_set = bool(os.getenv("ANTHROPIC_API_KEY"))
    st.markdown(f"**Anthropic key:** {'✅ detected' if key_set else '❌ not set'}")
    if not key_set:
        st.warning("Set ANTHROPIC_API_KEY (env or .env) to enable the chat.")
    st.text_input(
        "Model", value=os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6"), key="model_name",
        help="Any Anthropic model with tool calling (e.g. claude-sonnet-4-6, claude-opus-4-8).",
    )
    st.divider()
    st.markdown("**Try asking:** *(click to send)*")
    for i, example in enumerate(EXAMPLE_PROMPTS):
        if st.button(example, key=f"example_{i}", use_container_width=True):
            # Stash it; the chat block below picks it up on this same rerun.
            st.session_state.pending_prompt = example
    if st.button("Reset conversation"):
        st.session_state.pop("agent", None)
        st.session_state.pop("history", None)
        st.rerun()

# --- Session state ----------------------------------------------------------
if "history" not in st.session_state:
    st.session_state.history = []  # list of (role, text)
if "agent" not in st.session_state:
    st.session_state.agent = Agent(model=st.session_state.get("model_name"))

# --- Render transcript ------------------------------------------------------
for role, text in st.session_state.history:
    with st.chat_message(role):
        st.markdown(text)

# --- Input ------------------------------------------------------------------
# A prompt can come from the chat box OR from clicking a "Try asking" button
# (which stored it in session_state). Either way it flows through the same path.
typed = st.chat_input("Ask about airport investment candidacy, congestion, long-haul share…")
prompt = typed or st.session_state.pop("pending_prompt", None)
if prompt:
    st.session_state.history.append(("user", prompt))
    with st.chat_message("user"):
        st.markdown(prompt)

    with st.chat_message("assistant"):
        # Live activity log so the user can see the agent is working, not stuck.
        # Each progress event is appended as its own line and the running step is
        # shown as the status header until the final answer is ready.
        status = st.status("Starting…", expanded=True)
        steps: list[str] = []

        def on_progress(message: str) -> None:
            steps.append(message)
            status.update(label=message)
            status.write(message)

        try:
            answer = st.session_state.agent.ask(prompt, progress=on_progress)
            status.update(label="Done", state="complete", expanded=False)
            st.markdown(answer)
            st.session_state.history.append(("assistant", answer))
        except LLMNotConfigured as exc:
            status.update(label="Not configured", state="error", expanded=False)
            st.error(str(exc))
        except Exception:  # keep the UI calm; full detail goes to the logs only
            status.update(label="Error", state="error", expanded=False)
            logger.exception("Unhandled error while answering a user turn")
            st.error(
                "Sorry — there was a problem getting an answer. Please try again "
                "in a moment. (Details have been logged for the team.)"
            )
