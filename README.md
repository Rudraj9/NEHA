# NEHA — Personal AI Assistant

A modular Python-based terminal AI assistant designed for study, coding assistance, and conceptual guidance. NEHA combines cloud-based large language model (LLM) inference via the Groq API with flexible speech synthesis (Sarvam AI Bulbul & Windows SAPI5) and **on-demand microphone input with multilingual Speech-to-Text (STT)** powered by Groq Whisper.

---

## 1. Project Overview

NEHA is an interactive terminal assistant built to provide conversational guidance for programming, computer science studies, and daily problem-solving in natural, beginner-friendly Roman Hinglish.

Key architectural characteristics:
- **Terminal Interface**: Operates via a clean interactive command-line loop.
- **Hosted Cloud Inference**: Uses the official Groq Python SDK to interface with hosted open-weight models (e.g., Llama and GPT-OSS families) with low latency.
- **On-Demand Speech-to-Text (STT)**: Captures audio on-demand with `/listen`, evaluates silence locally using an RMS threshold, transcribes via Groq Whisper (`whisper-large-v3-turbo`), and provides interactive review ([Enter], `/edit`, `/cancel`) before submitting to the chat loop.
- **Dual Text-to-Speech Architecture**:
  - **Sarvam AI Bulbul (Primary / Cloud)**: Generates natural, fluent Indian voice synthesis with native Hindi and code-mixed Hinglish pronunciation.
  - **Windows SAPI5 (Offline Fallback)**: Delivers offline speech synthesis via `pyttsx3` when internet access is unavailable or offline operation is explicitly chosen.
- **Scoped Operational Boundaries**: NEHA acts only through a fixed set of safe tools (see section 12): it never runs shell commands or arbitrary code, opens apps only from an allowlist, and reads files only inside the lab folder. The microphone and webcam are used only when you switch them on.

---

## 2. Key Features

- **Multi-Turn Contextual Dialogue**: Maintains conversational context across turns within an active session, allowing follow-up questions and iterative explanations.
- **On-Demand Microphone Capture (`/listen`)**: Records voice input on demand for a configurable duration (default 8s, max 30s) and releases the audio hardware immediately upon completion or cancellation.
- **Multilingual Speech Recognition**: Transcribes spoken Hindi, English, and mixed Hindi-English (Hinglish) faithfully using Groq's `whisper-large-v3-turbo` model without forced translation.
- **Local Silence Pre-Screening**: Evaluates root-mean-square (RMS) audio volume locally before uploading; silent recordings are discarded immediately without wasting STT tokens or calling the chat model.
- **Interactive Transcript Review**: Presents the recognized text with three clear choices:
  - `[Enter]`: Confirm and send transcript directly to NEHA.
  - `/edit`: Replace or refine the transcript with typed text.
  - `/cancel`: Discard the transcript and cleanly return to the chat prompt.
- **Microphone Device Enumeration (`/mic list`)**: Inspects and lists all available audio input devices, identifying system defaults and facilitating custom selection via `MIC_DEVICE`.
- **Bounded Session Memory**: Employs an in-memory history window (configurable via `MAX_CONVERSATION_TURNS`) to retain recent message pairs while discarding older turns to manage context size.
- **Zero-State History Isolation**: Failed, silent, or cancelled voice operations never leave incomplete turns in session memory.
- **High-Fidelity Indian Text-to-Speech (TTS)**: Leverages Sarvam AI's Bulbul models for natural Hinglish pronunciation while keeping terminal responses rendered in clean Roman script.
- **Offline Fallback Voice**: Preserves local Windows SAPI5 (`pyttsx3`) as an explicitly selectable offline provider (`TTS_PROVIDER=local` or `/voice local`).
- **Runtime Voice Controls**: Allows toggling audio on or off (`/voice on`, `/voice off`), switching providers (`/voice sarvam`, `/voice local`), and inspecting speech engine diagnostics (`/voice status`) during an active session without interrupting conversation state.

---

## 3. Architecture

The application is structured into decoupled packages separating the terminal loop, LLM communication, personality configuration, audio recording, and audio synthesis:

```mermaid
flowchart TD
    User([User Terminal]) -->|Text Input / Commands| Main[main.py: Interactive Loop]
    
    %% Local Commands
    Main -->|Local Command: clear| BrainMemory[(assistant/brain.py: Session History)]
    Main -->|Local Command: /voice| TTSConfig[voice/tts.py: Voice Settings]
    Main -->|Local Command: /mic list| MicListing[voice/recorder.py: Device Enumeration]
    Main -->|Exit Command: quit / Ctrl+C| Shutdown[Safe Cleanup & Exit]
    
    %% Speech-to-Text Path
    Main -->|Voice Command: /listen| Recorder[voice/recorder.py: Audio Capture]
    Recorder -->|Open Stream| MicHardware([Microphone])
    MicHardware -->|16-bit PCM Audio Frames| Recorder
    Recorder -->|Close Stream Immediately| MicHardware
    Recorder -->|Local Silence Check: RMS < Threshold?| SilenceCheck{Is Silent?}
    SilenceCheck -->|Yes: Discard Audio| Main
    SilenceCheck -->|No: In-Memory WAV Bytes| STTClient[voice/stt.py: Groq STT Client]
    
    STTClient -->|HTTPS Multipart: audio.wav| GroqSTTAPI["Groq Whisper STT API (whisper-large-v3-turbo)"]
    GroqSTTAPI -->|JSON Transcript| STTClient
    STTClient -->|Recognized Text| ReviewPrompt{Review: Enter / /edit / /cancel}
    ReviewPrompt -->|/cancel: Discard| Main
    ReviewPrompt -->|/edit: Typed Replacement| ConfirmedText[Confirmed Query Text]
    ReviewPrompt -->|Enter: Keep Transcript| ConfirmedText
    
    %% Conversation Brain Path
    ConfirmedText --> Brain[assistant/brain.py: Conversation Engine]
    Main -->|Normal Typed Chat| Brain
    SystemPrompt[assistant/personality.py: System Prompt] -->|Prepend Persona| Brain
    BrainMemory <-->|Retrieve / Update Turns| Brain
    
    Brain -->|HTTPS Payload: System + History + Query| GroqChatAPI["Groq Cloud API (Remote Inference)"]
    GroqChatAPI -->|Generated Completion| Brain
    
    Brain -->|Clean Response Text| Main
    Main -->|Print Roman Hinglish to Console| User
    
    %% Text-to-Speech Path
    Main -->|Check if Error| VoiceFilter{is_error_response?}
    VoiceFilter -->|Yes: Suppress Audio| Main
    VoiceFilter -->|No: Pass Clean Text| TTSRouter[voice/tts.py: TTS Router]
    
    TTSRouter -->|TTS_PROVIDER = sarvam| SarvamMod[voice/sarvam_tts.py]
    TTSRouter -->|TTS_PROVIDER = local| LocalMod[voice/local_tts.py]
    
    SarvamMod -->|HTTPS REST Request| SarvamAPI["Sarvam AI Bulbul API (Cloud TTS)"]
    SarvamAPI -->|Base64 WAV Audio| SarvamMod
    SarvamMod -->|In-Memory Playback (winsound)| Speaker([Speakers / Headphones])
    
    LocalMod -->|Windows COM SAPI5| Speaker
```

### Data Flow & Network Requirements

1. **Microphone Recording (100% Local & On-Demand)**:
   - Microphone hardware is opened **only** when `/listen` is typed.
   - Captured at 16,000 Hz (or device native rate), 1-channel mono, 16-bit PCM.
   - Audio is buffered entirely in memory. Zero audio files are saved to disk.
   - The microphone stream is closed before silence checking and transcription begin.
2. **Local Silence Pre-Screening (100% Local)**:
   - Root Mean Square (RMS) volume is computed across all audio samples.
   - If `RMS < SILENCE_THRESHOLD` (default: 300), the recording is deemed silent and discarded immediately. No network requests are made.
3. **Speech-to-Text Transcription (Remote HTTPS)**:
   - Non-silent WAV bytes are transmitted in-memory over HTTPS to Groq's transcription endpoint (`client.audio.transcriptions.create`).
   - Transcription uses `whisper-large-v3-turbo` by default.
   - Language is auto-detected to preserve mixed Hindi-English (Hinglish) as spoken.
4. **Interactive Review (100% Local)**:
   - The transcript is displayed to the user for review.
   - Only confirmed text enters the conversation flow. Spoken command words (such as "exit" or "clear") are treated strictly as conversational text, never as terminal commands.
5. **Chat Completion & Speech Output**:
   - The confirmed query is passed to Groq Chat API (`assistant/brain.py`).
   - The assistant's response is printed to the terminal, and spoken aloud via the active TTS engine (`voice/tts.py`).

---

## 4. Technology Stack

| Technology | Role | Purpose |
| :--- | :--- | :--- |
| **Python** | Core Language | Application logic, session state management, and command handling |
| **groq** (`>=0.18.0`) | LLM & STT Client SDK | Official SDK for chat completions and Whisper Speech-to-Text transcription |
| **sounddevice** (`>=0.5.0`) | Audio Capture | Windows-compatible PortAudio wrapper for on-demand microphone recording |
| **numpy** (`>=1.26.0`) | Audio Processing | Vectorized RMS volume calculation for local silence pre-screening |
| **pywebview** (`>=6.0.0`) | Native Desktop GUI | Native Windows desktop wrapper powered by Microsoft Edge WebView2 |
| **HTML5 / CSS3 / Vanilla JS** | UI Presentation | Sci-fi translucent glassmorphic interface, Canvas 2D abstract AI presence |
| **python-dotenv** (`>=1.0.0`) | Configuration | Securely loads environment configuration from a local `.env` file |
| **requests** (`>=2.31.0`) | HTTP Client | REST API communication with Sarvam AI Bulbul Text-to-Speech service |
| **Sarvam AI Bulbul** | Cloud TTS API | Neural Indian text-to-speech providing native Hindi & Hinglish pronunciation |
| **pyttsx3** (`>=2.90`) | Offline Text-to-Speech | Local cross-platform TTS library wrapping native system audio engines |
| **pywin32** (`>=300`) | OS Integration | Python COM extensions providing interface bindings for the Windows SAPI5 driver |
| **Windows SAPI5 / winsound** | Native Windows Services | Built-in Windows audio playback (`winsound`) and offline speech backend (`SAPI5`) |

---

## 5. Project Structure

```text
NEHA/
├── desktop.py                  # Native Desktop GUI launcher (pywebview / WebView2)
├── main.py                     # Terminal CLI interactive loop and command router
├── desktop_app/                # Desktop application package
│   ├── __init__.py             # Public module interface exports
│   └── bridge.py               # Thread-safe JS-to-Python bridge controller
├── ui/                         # Desktop user interface assets
│   ├── index.html              # Clean semantic HTML5 desktop structure
│   ├── styles.css              # Deep midnight sci-fi glassmorphic styling
│   ├── orb.js                  # Canvas 2D abstract AI presence with reactive states
│   └── app.js                  # Frontend state machine, review card, and event bindings
├── assistant/                  # Conversational intelligence package
│   ├── __init__.py             # Public module interface exports
│   ├── brain.py                # Groq chat client, bounded history buffer, and error handling
│   └── personality.py          # Assistant identity, system prompt, and welcome banner
├── voice/                      # Audio input & output package
│   ├── __init__.py             # Public voice interface exports (record, transcribe, speak, controls)
│   ├── recorder.py             # Microphone capture, early-stop, device enumeration, RMS silence
│   ├── stt.py                  # Groq Whisper transcription client and error handling
│   ├── tts.py                  # Unified TTS routing and playback management
│   ├── sarvam_tts.py           # Sarvam AI Bulbul cloud TTS integration and chunking
│   └── local_tts.py            # Windows SAPI5 / pyttsx3 offline speech engine
├── test_desktop_bridge.py      # Automated verification suite for desktop bridge controller
├── test_voice_input.py         # Mocked automated test suite for STT and recording workflows
├── requirements.txt            # Python package dependencies
├── .env.example                # Configuration template with placeholder variable declarations
├── .gitignore                  # Exclusion rules for virtual environments, secrets (.env), and bytecode
└── README.md                   # Technical project documentation and setup guide
```

---

## 6. Getting Started

### Prerequisites
- **Operating System**: Windows 10 or Windows 11.
- **Python**: Python 3.8+ (tested and verified with Python 3.13).
- **Microsoft Edge WebView2**: Preinstalled on Windows 10/11 (powers native pywebview desktop window).
- **Microphone**: Any functional built-in microphone, USB headset, or virtual audio device.
- **Groq API Key**: A free or paid API key obtained from the [Groq Console](https://console.groq.com/keys).

### Installation & Setup (Windows PowerShell)

1. **Navigate to the repository:**
   ```powershell
   Set-Location c:\Users\ASUS\OneDrive\Desktop\NEHA
   ```

2. **Activate the virtual environment:**
   ```powershell
   .\.venv\Scripts\Activate.ps1
   ```

3. **Install dependencies:**
   ```powershell
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

4. **Configure environment variables:**
   Create `.env` from `.env.example` if not already present:
   ```powershell
   if (-not (Test-Path .env)) { Copy-Item .env.example .env }
   ```

5. **Set your API credentials:**
   Open `.env` in any text editor and populate `GROQ_API_KEY`:
   ```ini
   GROQ_API_KEY=gsk_your_actual_groq_api_key_here
   ```

6. **Launch the Desktop Application (Recommended):**
   ```powershell
   .\.venv\Scripts\python.exe desktop.py
   ```
   *(To run in a local web browser fallback, use: `.\.venv\Scripts\python.exe desktop.py --browser`)*

7. **Or launch the Classic Terminal Interface:**
   ```powershell
   .\.venv\Scripts\python.exe main.py
   ```

---

## 7. Configuration

All configuration is loaded automatically from `.env` at startup:

### Core & LLM Settings
| Variable | Required | Default | Example | Description |
| :--- | :---: | :--- | :--- | :--- |
| `GROQ_API_KEY` | **Yes** | None | `gsk_...` | Groq API key used for both Chat Completions and Whisper STT. |
| `GROQ_MODEL` | No | `llama-3.3-70b-versatile` | `llama-3.3-70b-versatile` | Model identifier for conversational answers. |
| `MAX_CONVERSATION_TURNS` | No | `10` | `10` | Maximum dialogue turns retained in memory. |

### Speech-to-Text (STT) & Microphone Settings
| Variable | Required | Default | Example | Description |
| :--- | :---: | :--- | :--- | :--- |
| `GROQ_STT_MODEL` | No | `whisper-large-v3-turbo` | `whisper-large-v3-turbo` | Groq Whisper model ID (`whisper-large-v3-turbo` or `whisper-large-v3`). |
| `GROQ_STT_LANGUAGE` | No | *(empty / auto-detect)* | `hi` or `en` | Optional ISO-639-1 code. Empty enables multilingual auto-detect for Hinglish. |
| `RECORDING_DURATION` | No | `8` | `8` | Recording length in seconds (clamped between `1` and `30`). |
| `SILENCE_THRESHOLD` | No | `300` | `300` | RMS volume threshold. Audio below this level is discarded locally. |
| `MIC_DEVICE` | No | *(empty / default)* | `1` or `Realtek` | Device index number or name substring from `/mic list`. |

### Text-to-Speech (TTS) Settings
| Variable | Required | Default | Example | Description |
| :--- | :---: | :--- | :--- | :--- |
| `VOICE_ENABLED` | No | `true` | `true` | Enables or disables speech output on launch (`true`/`false`). |
| `TTS_PROVIDER` | No | `sarvam` (if key set) else `local` | `sarvam` | Active speech provider: `sarvam` or `local`. |
| `SARVAM_API_KEY` | Conditional | None | `your_key_here` | Required when using Sarvam Bulbul TTS. |
| `SARVAM_TTS_MODEL` | No | `bulbul:v3` | `bulbul:v3` | Bulbul model identifier. |
| `SARVAM_TTS_VOICE` | No | `neha` | `neha` | Speaker persona ID. |
| `SARVAM_TTS_LANGUAGE` | No | `hi-IN` | `hi-IN` | BCP-47 language code. |
| `SARVAM_TTS_PACE` | No | `1.0` | `1.0` | Speech playback speed multiplier (`0.5` - `2.0`). |
| `VOICE_RATE` | No | `175` | `175` | Local SAPI5 speech rate in words per minute (`100` - `300`). |

---

## 8. Usage & Commands

### Terminal Commands

| Command | Action |
| :--- | :--- |
| `/listen` *(or `listen`)* | Starts on-demand microphone recording for the configured duration. |
| `/mic list` *(or `mic list`)* | Displays all input-capable audio devices and highlights the active microphone. |
| `<user text>` | Sends typed message to Groq; prints and speaks the response. |
| `/voice on` | Enables spoken audio responses. |
| `/voice off` | Mutes spoken audio responses (text-only mode). Microphone input remains active. |
| `/voice status` | Displays current voice settings without exposing sensitive credentials. |
| `/voice sarvam` | Switches TTS provider to Sarvam AI Bulbul (Cloud). |
| `/voice local` | Switches TTS provider to Local Windows SAPI5 (Offline). |
| `clear` | Clears conversation memory history. |
| `exit` *(or `quit`)* | Stops any active audio and exits cleanly. |
| `Ctrl + C` | During recording: cancels capture and returns to prompt. At prompt: exits cleanly. |

### The `/listen` Interaction Flow

```text
Rocky > /listen

[NEHA Recording]: Microphone initialize ho raha hai...
[NEHA Recording]: Microphone active hai! Kripya boliye... (8s limit, Press Ctrl+C to cancel)
[NEHA]: Recording complete. Microphone band ho gaya.
[NEHA Transcribing]: Audio Groq STT model 'whisper-large-v3-turbo' par transcribe ho raha hai...

-----------------------------------------------------------------
[NEHA Review Transcript]:
"NEHA, Python mein list aur tuple ka difference samjhao."

Options:
  [Enter]  : Send transcript to NEHA
  /edit    : Replace or edit with typed text
  /cancel  : Discard transcript and return to chat
-----------------------------------------------------------------
Action > 

Rocky (Voice) > NEHA, Python mein list aur tuple ka difference samjhao.

NEHA > Python mein list mutable hoti hai (items change kiye ja sakte hain) jabki tuple immutable hota hai (create hone ke baad change nahi hota).
```

---

## 9. Limitations & Troubleshooting

### Troubleshooting

1. **Silence Warning / Transcript Discarded**:
   - *Message*: `Audio bohot shaant (silent) tha ya aawaaz detect nahi hui (RMS: ... < threshold: 300.0)`.
   - *Cause*: Microphone input volume is low, muted, or speaker was too far away.
   - *Fix*: Check Windows Microphone volume (`Settings > System > Sound > Input`). Lower `SILENCE_THRESHOLD` in `.env` (e.g. `SILENCE_THRESHOLD=150`).
2. **Missing Microphone or Permission Denied**:
   - *Message*: `Microphone capture error: [PaErrorCode -9996] Invalid device`.
   - *Fix*: Verify microphone is plugged in. Check Windows Privacy (`Settings > Privacy & Security > Microphone`) to ensure desktop apps have microphone access. Run `/mic list` to find the correct device index.
3. **Transcription Rate Limit or Model Error**:
   - *Message*: `[Rate Limit Notice]` or `[Model Error]`.
   - *Fix*: Wait a few seconds before retrying `/listen`. Verify `GROQ_STT_MODEL` is set to `whisper-large-v3-turbo` in `.env`.
4. **Cancellation During Transcription**:
   - Pressing `Ctrl+C` during transcription aborts local waiting immediately. Note that if Groq's cloud endpoint already received the request, it may still process it server-side.

---

## 10. Privacy & Audio Safety

- **Ephemeral In-Memory Audio**: Audio captured from the microphone is buffered in memory as WAV bytes. It is **never** written to local disk, stored in temporary files, or retained after transcription completes.
- **No Continuous Listening**: The microphone is opened **only** during `/listen` and is explicitly closed before transcription begins. There are no background listeners or wake words.
- **Credential Protection**: API keys are loaded via `.env` and never logged or exposed.
- **Separate API Accounting**: STT transcription and LLM chat completions are distinct API operations with separate Groq usage and token accounting.

---

## 11. Verification

### Automated Verification (Mocked)

Run the automated test suite inside `.venv`:
```powershell
.\.venv\Scripts\python.exe test_voice_input.py
```
This runs 14 automated tests covering:
- Normal typed chat path preservation.
- Single capture and transcription per `/listen`.
- Confirmation, `/edit`, and `/cancel` behaviors.
- Local silence threshold discard.
- Empty transcripts and API failure handling.
- Safe device release on `Ctrl+C`.
- Voice mute independence.
- Spoken words protection (never executed as commands).
- Stream lifecycle closure guarantees.

### Manual Verification Checklist (Real Hardware)

1. Launch NEHA: `.\.venv\Scripts\python.exe main.py`
2. Check available microphones: type `/mic list`
3. Test recording and confirmation:
   - Type `/listen`
   - When `Microphone active hai!` appears, speak: *"NEHA, Python mein list aur tuple ka difference samjhao."*
   - Wait for recording to complete (8 seconds).
   - Verify transcript is displayed accurately.
   - Press Enter to send.
   - Verify NEHA responds in Roman Hinglish and speaks the response aloud.
4. Test `/edit`: Type `/listen`, speak anything, at the review prompt type `/edit`, enter a new question, and verify the edited question is sent.
5. Test `/cancel`: Type `/listen`, speak anything, at the review prompt type `/cancel`, verify returned to prompt without calling chat.
6. Test silence discard: Type `/listen` and remain completely silent. Verify silence notice is displayed and chat model is not called.
7. Test `Ctrl+C`: Type `/listen` and immediately press `Ctrl+C`. Verify recording is cancelled cleanly.

---

## 11. Hands-Free Voice-First Experience & Desktop UI

NEHA features a futuristic, hands-free voice experience centered around a luminous animated Canvas AI orb.

### Desired Hands-Free Flow
1. User enables **Hands-free** mode using the centerpiece toggle button.
2. Say: **“Hi NEHA”**.
3. The orb pulses with a vivid activation aura.
4. NEHA immediately acknowledges: **“Haan Rocky, bolo.”** (blocking, pre-cached audio, zero LLM calls).
5. Voice Activity Detection (VAD) opens with pre-roll buffering and captures your question naturally (Initial timeout: 10.0s, Silence duration: ~1.3s, Max duration: 30.0s).
6. Recording ends automatically when you finish speaking and submits transcript without confirmation.
7. Audio is transcribed via Whisper and sent through the Groq conversation flow.
8. NEHA speaks its response using Sarvam Bulbul or local SAPI5.
9. A follow-up listening window opens automatically (default: 15.0s). You can continue speaking without repeating the wake phrase.
10. **Spoken Stop Commands**: Saying standalone “Bas NEHA” or “Stop listening” (or Hindi “बस नेहा”) ends the active conversation immediately and returns to waiting for “Hi NEHA” without making any LLM call. If you remain silent until the follow-up timeout (15s) expires, it quietly returns to waiting for “Hi NEHA” without cloud calls.

### Audio Stream Ownership & Safety
- **Single Coordinated Owner**: Wake-word spotter and microphone recording stream never run concurrently.
- **Echo Suppression**: Microphone capture is strictly paused and closed while NEHA is acknowledging, generating, or speaking answers.
- **Pre-Roll Audio Preservation**: A 450ms circular ring buffer ensures the opening syllables/words of the question are never clipped.
- **Spoken Stop Command Isolation**: Normalized standalone matching ensures queries containing the words (e.g. “What does stop listening mean?”) remain normal chat questions.
- **Debounce Protection**: Wake detection applies a cooldown to avoid double triggers.

### Local Vosk Setup for "Hi NEHA" (100% Local & Free)
Local wake-word detection runs on-device using Vosk (Kaldi-based offline speech recognizer under Apache 2.0).
It requires **zero subscriptions, zero accounts, and zero API keys**.

1. **Download Local Model**:
   Download the small, lightweight English acoustic model (~40 MB zip, extracts to ~100 MB):
   [https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip](https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip)
2. **Extract to `models/` Directory**:
   Extract the archive so that the folder exists at:
   `models/vosk-model-small-en-us-0.15/`
3. **Validate with Standalone Diagnostic Tool**:
   Run the hardware and vocabulary verification script:
   ```powershell
   .\.venv\Scripts\python.exe tools/test_vosk_wake.py --grammar --show-partials
   ```
   Say "Hi NEHA" into your microphone to verify detection before launching the desktop application.
4. **Configuration in `.env` (Optional)**:
   ```env
   VOSK_MODEL_PATH=models/vosk-model-small-en-us-0.15
   WAKE_WORD_COOLDOWN=2.0
   HANDS_FREE_ENABLED=false
   ```
*Note: If unconfigured or the model folder is missing, the UI clearly displays "Setup required" and opens the local model setup checklist modal when Hands-Free is clicked.*

### Desktop Launch & Verification
```powershell
# Launch Desktop UI
.\.venv\Scripts\python.exe desktop.py

# Run Automated Test Suite
.\.venv\Scripts\python.exe -m unittest discover -s . -p "test_*.py"
```

### Manual Verification Checklist (Microphone & Headset)
1. **Saying “Hi NEHA”**: Say “Hi NEHA”; verify orb activates and NEHA immediately says “Haan Rocky, bolo.”
2. **Asking a Question After Acknowledgment**: After acknowledgment finishes speaking, speak your question; verify automatic endpointing and answer generation.
3. **Multi-Turn Follow-Up Without Wake Word**: After NEHA finishes speaking, wait for “Ready for your next question.” Speak two follow-up questions in succession without repeating “Hi NEHA”.
4. **Saying “Bas NEHA” / “Stop listening”**: During active listening or follow-up, say “Bas NEHA”; verify active conversation ends immediately and returns to “Say Hi NEHA.” without an LLM chat turn.
5. **Reactivating with “Hi NEHA”**: Say “Hi NEHA” again; verify it awakens with acknowledgment and accepts a new question.
6. **Inactivity Silence Timeout**: In follow-up window, remain silent for 15 seconds; verify it returns quietly to “Say Hi NEHA.” without cloud API calls.
7. **Turning Mic OFF**: Click Hands-Free toggle to turn it OFF; verify microphone capture is completely closed and no further wake activation occurs.

---

## 12. Jarvis Mode: Abilities, Memory, Multilingual & Gestures

NEHA is now a personal assistant, lab partner and co-pilot: she can *do* things, remember you across restarts, talk in your language, and respond to hand gestures.

### Abilities (Groq tool calling)
The model decides when to call these tools (`assistant/tools.py`). Each action shows up as a ⚡ toast in the desktop app or a `[⚡ ...]` line in the terminal.

| Ask NEHA… | Tool |
|---|---|
| "23.7 guna 41.9?", "period of a 1 m pendulum?" | `calculate` (exact; safe AST evaluator, no code execution) |
| "Yaad rakhna ki mera lab Friday ko hai" / "woh bhool jao" | `remember` / `forget` (saved to `data/memory.json`) |
| "YouTube kholo", "docs.python.org kholo" | `open_website` (http/https only) |
| "YouTube pe Ohm's law search karo" | `web_search` (google, youtube, wikipedia, github, stackoverflow, scholar) |
| "Notepad / VS Code / calculator khol do" | `open_app` (fixed allowlist only) |
| "Battery kitni hai?" | `system_status` (battery, RAM, disk, uptime) |
| "10 minute ka timer, titration" | `set_timer` / `list_timers` / `cancel_timer` (NEHA announces aloud) |
| "Note karo: R1 = 218 ohm" / "last lab notes padho" | `add_lab_note` / `read_lab_notes` (`data/lab_notebook.md`) |
| "Lab folder mein kya hai?" / "readings.csv analyse karo" | `list_lab_files` / `read_lab_file` (read-only, sandboxed to `LAB_DIR`) |

Terminal extras: `/memory` lists what NEHA remembers, `/forget <id or text>` deletes it. Set `NEHA_TOOLS_ENABLED=false` to go back to chat-only.

### Multilingual
- **Speech-to-text**: Whisper auto-detects the spoken language (leave `GROQ_STT_LANGUAGE` empty).
- **Replies**: NEHA answers in the language *and script* you used: Roman Hinglish stays Roman, Tamil gets Tamil script, Spanish gets Spanish.
- **Voice**: with Sarvam, the voice language is picked automatically from the reply's script (hi, bn, ta, te, kn, ml, gu, pa, od). Set `SARVAM_AUTO_LANGUAGE=false` to always use `SARVAM_TTS_LANGUAGE`. Local SAPI5 can only speak languages that have a Windows voice installed.

### Hand Gestures (desktop app)
Click the ✋ button next to the mic. The webcam is processed locally by MediaPipe and frames are never saved or uploaded.

| Gesture | Action |
|---|---|
| 👍 Thumb up | Start listening; when the transcript review card is open, **send** it |
| ✋ Open palm | Stop NEHA speaking (or finish recording) |
| 👎 Thumb down | Discard the transcript / cancel recording |
| ✌️ Victory | Mute / unmute voice replies |
| ☝️ Pointing up | Open / close the chat drawer |

A gesture fires once after being held steady for ~⅓ s; lower your hand to repeat it. Tune with `GESTURE_HOLD_FRAMES`, `GESTURE_MIN_SCORE`, `GESTURE_COOLDOWN`, `GESTURE_CAMERA_INDEX`. The gesture model (`models/gesture_recognizer.task`, ~8 MB) downloads automatically on first use. Check your camera with:

```powershell
.venv\Scripts\python.exe tools\test_gestures.py
```

### Tests
```powershell
.venv\Scripts\python.exe -m unittest test_abilities test_desktop_bridge test_voice_input test_handsfree
```

---

## 13. Author & License

- **Author**: Rudra Narayan Jena
- **License**: All rights reserved.

