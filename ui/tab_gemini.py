"""Ask Gemini tab: unified 1-click chat + voice composer and streaming Cloud Q&A."""

from __future__ import annotations

from typing import Any

import streamlit as st

from core.gemini_chat import (
    AVAILABLE_GEMINI_MODELS,
    ask_portfolio_gemini,
    load_env_api_key,
    save_env_api_key,
    stream_portfolio_gemini,
    transcribe_audio_via_gemini,
)
from ui.sidebar import SidebarSelection


def _collect_vocabulary_hints(snapshot: dict[str, Any] | None) -> list[str]:
    """Collect unique fund/stock/advisory names from the snapshot to sharpen voice spelling."""
    if not isinstance(snapshot, dict):
        return []
    hints: list[str] = []
    seen: set[str] = set()
    for bucket in ("equity_holdings", "mf_holdings", "holdings"):
        for item in snapshot.get(bucket) or []:
            if not isinstance(item, dict):
                continue
            for raw in (item.get("advisory_source"), item.get("symbol"), item.get("scheme_name")):
                val = str(raw or "").strip()
                if not val or val.lower() == "self":
                    continue
                if len(val) > 48:
                    val = " ".join(val.split()[:4])
                low = val.lower()
                if low not in seen:
                    seen.add(low)
                    hints.append(val)
    return hints[:35]


def _resolve_chat_submission(
    submission: Any,
    api_key: str,
    snapshot: dict[str, Any] | None,
) -> str:
    """Extract typed text and/or transcribe recorded voice into a single clean prompt."""
    if submission is None:
        return ""
    if isinstance(submission, str):
        return submission.strip()

    typed = str(getattr(submission, "text", None) or "").strip()
    audio_file = getattr(submission, "audio", None)
    if audio_file is None:
        return typed

    audio_bytes = audio_file.getvalue()
    if not audio_bytes:
        return typed

    with st.spinner("Transcribing voice with Gemini..."):
        transcript = transcribe_audio_via_gemini(
            audio_bytes=audio_bytes,
            mime_type=getattr(audio_file, "type", None) or "audio/wav",
            api_key=api_key,
            vocabulary_hints=_collect_vocabulary_hints(snapshot),
        )
    if not transcript:
        return typed
    return f"{typed} {transcript}".strip() if typed else transcript


def render_gemini_tab(
    selection: SidebarSelection,
    snapshot: dict[str, Any] | None = None,
) -> None:
    """Render the Gemini portfolio chat interface wired to the active SQLite database."""
    if "gemini_api_key" not in st.session_state:
        st.session_state["gemini_api_key"] = load_env_api_key()
    if "gemini_chat_history" not in st.session_state:
        st.session_state["gemini_chat_history"] = []
    if "gemini_model_choice" not in st.session_state or st.session_state["gemini_model_choice"] not in AVAILABLE_GEMINI_MODELS:
        st.session_state["gemini_model_choice"] = AVAILABLE_GEMINI_MODELS[0]

    current_key = st.session_state["gemini_api_key"]
    active_model = st.session_state["gemini_model_choice"]

    col_hdr, col_model, col_clear = st.columns([2.8, 1.5, 1.0], vertical_alignment="center")
    with col_hdr:
        st.subheader("Ask Gemini About Your Portfolio")
        st.caption(
            f"Scope: **{selection.owner_label}** · Model: `{active_model}` · "
            "Streams raw portfolio & transaction data straight to Gemini Cloud."
        )
    with col_model:
        active_model = st.selectbox(
            "Model",
            options=AVAILABLE_GEMINI_MODELS,
            key="gemini_model_choice",
            label_visibility="collapsed",
        )
    with col_clear:
        if st.button("Clear Chat", icon=":material/delete_sweep:", width="stretch", key="clear_gemini_chat"):
            st.session_state["gemini_chat_history"] = []
            st.rerun()

    with st.expander(
        "Settings & Configuration" + (" (Configured)" if current_key else " (API Key Required)"),
        expanded=not bool(current_key),
    ):
        enable_live_tools = st.toggle(
            "Enable live benchmark backtest tools (slower multi-turn)",
            value=False,
            key="gemini_enable_tools",
            help="Off by default: streams raw portfolio data directly to Gemini Cloud in one fast shot.",
        )
        st.markdown(
            "Get an API key from [Google AI Studio](https://aistudio.google.com/apikey). "
            "Saving writes only to your local `.env` file."
        )
        key_input = st.text_input(
            "GEMINI_API_KEY",
            value=current_key,
            type="password",
            placeholder="AIza...",
            key="gemini_api_key_input",
        )
        btn_col1, btn_col2 = st.columns(2, vertical_alignment="center")
        with btn_col1:
            if st.button("Use for This Session", width="stretch", key="use_key_session"):
                st.session_state["gemini_api_key"] = key_input.strip()
                st.success("API key active for this session.")
                st.rerun()
        with btn_col2:
            if st.button("Save to Local .env", type="primary", width="stretch", key="save_key_env"):
                if key_input.strip():
                    env_path = save_env_api_key(key_input.strip())
                    st.session_state["gemini_api_key"] = key_input.strip()
                    st.success(f"Saved key to {env_path.name}.")
                    st.rerun()
                else:
                    st.warning("Paste a valid API key first.")

    if not st.session_state["gemini_api_key"]:
        st.info("Open **Settings & Configuration** above and enter your `GEMINI_API_KEY` to start.")
        return

    _render_gemini_chat_fragment(
        selection=selection,
        snapshot=snapshot,
        model_choice=active_model,
        enable_live_tools=enable_live_tools,
    )


@st.fragment
def _render_gemini_chat_fragment(
    selection: SidebarSelection,
    snapshot: dict[str, Any] | None,
    model_choice: str,
    enable_live_tools: bool,
) -> None:
    """Render conversation history and unified native text+voice chat input."""
    for msg in st.session_state["gemini_chat_history"]:
        with st.chat_message(msg["role"]):
            st.markdown(msg["content"])
            tools_used = msg.get("tools_used")
            if tools_used:
                with st.expander(f"Tools queried ({len(tools_used)})", expanded=False):
                    for item in tools_used:
                        st.code(f"{item['tool']}({item['args']})", language="python")

    submission = st.chat_input(
        "Ask about your portfolio, or tap the mic to speak...",
        accept_audio=True,
        audio_sample_rate=16000,
        key="gemini_chat_input",
    )
    if submission is None:
        return

    try:
        user_prompt = _resolve_chat_submission(
            submission=submission,
            api_key=st.session_state["gemini_api_key"],
            snapshot=snapshot,
        )
    except Exception as exc:
        st.error(f"Voice transcription failed: {exc}")
        return

    if not user_prompt:
        st.warning("No clear speech or text detected — please try again.")
        return

    with st.chat_message("user"):
        st.markdown(user_prompt)

    prior_history = [
        {"role": m["role"], "content": m["content"]}
        for m in st.session_state["gemini_chat_history"]
    ]

    with st.chat_message("assistant"):
        try:
            tools_used: list[dict[str, Any]] = []
            if enable_live_tools:
                with st.spinner("Running benchmark/DB tools & querying Gemini..."):
                    result = ask_portfolio_gemini(
                        prompt=user_prompt,
                        history=prior_history,
                        api_key=st.session_state["gemini_api_key"],
                        model=model_choice,
                        active_owner=selection.owner_label,
                        db_path=selection.db_path,
                        precomputed_snapshot=snapshot,
                        enable_tools=True,
                    )
                reply = result["reply"]
                tools_used = result["tools_used"]
                st.markdown(reply)
                if tools_used:
                    with st.expander(f"Tools queried ({len(tools_used)})", expanded=False):
                        for item in tools_used:
                            st.code(f"{item['tool']}({item['args']})", language="python")
            else:
                reply = str(
                    st.write_stream(
                        stream_portfolio_gemini(
                            prompt=user_prompt,
                            history=prior_history,
                            api_key=st.session_state["gemini_api_key"],
                            model=model_choice,
                            active_owner=selection.owner_label,
                            db_path=selection.db_path,
                            precomputed_snapshot=snapshot,
                        )
                    )
                )
            st.session_state["gemini_chat_history"].append(
                {"role": "user", "content": user_prompt}
            )
            st.session_state["gemini_chat_history"].append(
                {"role": "assistant", "content": reply, "tools_used": tools_used}
            )
            st.rerun(scope="fragment")
        except Exception as exc:
            st.error(f"Gemini request failed: {exc}")
