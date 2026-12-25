"""Zero-dependency voice-to-draft pipeline (ffmpeg + pluggable whisper-cpp / OpenAI-compatible STT)."""

from __future__ import annotations

import contextlib
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .core import (
    DRAFTS_DIRNAME,
    MemoryStore,
    atomic_write_text,
    dump_frontmatter,
    parse_frontmatter,
    safe_filename,
    slugify,
    today_iso,
)
from .security import redact_secrets


AUDIO_EXTENSIONS = frozenset({".m4a", ".opus", ".ogg", ".wav", ".mp3", ".webm", ".flac"})
DEFAULT_PREFIXES: tuple[str, ...] = ("mem-", "meet-")
DEFAULT_MODELS_DIR = Path.home() / ".local" / "share" / "whisper-cpp" / "models"
DEFAULT_WHISPER_MODEL = DEFAULT_MODELS_DIR / "ggml-large-v3-turbo-q5_0.bin"

_SILENCE_END_RE = re.compile(r"silence_end:\s*([0-9]+(?:\.[0-9]+)?)")


def classify_voice_kind(
    filename: str,
    prefixes: tuple[str, ...] = DEFAULT_PREFIXES,
) -> str | None:
    """Classify an audio filename by allowed prefix; return None if it should be skipped."""
    if not filename or filename.startswith(".") or ".syncthing." in filename:
        return None
    ext = Path(filename).suffix.lower()
    if ext not in AUDIO_EXTENSIONS:
        return None
    low = filename.lower()
    normalized = tuple(p.strip().lower() for p in prefixes if p.strip())
    if not normalized:
        return "voice"
    for pfx in normalized:
        if low.startswith(pfx):
            if pfx.startswith("meet"):
                return "meeting"
            if pfx.startswith("mem"):
                return "idea"
            return "voice"
    return None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(65_536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def is_file_stable(path: Path, min_age_seconds: float = 5.0) -> bool:
    """Ensure the audio file is non-empty, not actively synced, and idle for min_age_seconds."""
    if not path.is_file():
        return False
    syncthing_tmp = path.parent / f".syncthing.{path.name}.tmp"
    if syncthing_tmp.exists():
        return False
    try:
        st = path.stat()
    except OSError:
        return False
    if st.st_size <= 0:
        return False
    if min_age_seconds > 0 and (time.time() - st.st_mtime) < min_age_seconds:
        return False
    return True


def build_vocabulary_prompt(store: MemoryStore, max_chars: int = 360) -> str:
    """Build a compact domain vocabulary hint from active memory note titles/IDs."""
    terms: list[str] = []
    seen: set[str] = set()
    router_res = store.router_path.resolve()
    for note in store.iter_notes(include_archive=False):
        if note.resolve() == router_res:
            continue
        raw = note.read_text(encoding="utf-8", errors="replace")
        meta, _ = parse_frontmatter(raw)
        candidate = str(meta.get("title") or meta.get("id") or note.stem).strip()
        if not candidate:
            continue
        low = candidate.lower()
        if low not in seen:
            seen.add(low)
            terms.append(candidate)
    out = ""
    for term in terms:
        nxt = f"{out}, {term}" if out else term
        if len(nxt) > max_chars:
            break
        out = nxt
    return out


def probe_duration_sec(audio_path: Path) -> float:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 0.0
    try:
        res = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(audio_path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            return max(0.0, float(res.stdout.strip()))
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0.0
    return 0.0


def _detect_silence_points(wav_path: Path) -> list[float]:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return []
    try:
        res = subprocess.run(
            [
                ffmpeg,
                "-i",
                str(wav_path),
                "-af",
                "silencedetect=noise=-30dB:d=0.6",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        points = [float(m.group(1)) for m in _SILENCE_END_RE.finditer(res.stderr or "")]
        return sorted(set(points))
    except (OSError, subprocess.SubprocessError):
        return []


def _choose_chunk_ranges(duration: float, chunk_seconds: float, silence_points: list[float]) -> list[tuple[float, float]]:
    if duration <= chunk_seconds or chunk_seconds <= 0:
        return [(0.0, duration)]
    ranges: list[tuple[float, float]] = []
    start = 0.0
    window = min(90.0, chunk_seconds * 0.25)
    while start < duration:
        target = start + chunk_seconds
        if target >= duration:
            ranges.append((start, duration))
            break
        candidates = [p for p in silence_points if (target - window) <= p <= (target + window) and p > start + 30.0]
        if candidates:
            end = min(candidates, key=lambda p: abs(p - target))
            next_start = max(start + 1.0, end)
        else:
            end = target
            next_start = max(start + 1.0, end - 2.0)  # 2s overlap fallback
        ranges.append((start, min(end, duration)))
        start = next_start
    return ranges


def convert_and_chunk_audio(
    audio_path: Path,
    tmp_dir: Path,
    *,
    chunk_minutes: int = 10,
) -> tuple[list[Path], float]:
    """Convert audio to 16 kHz mono PCM WAV and split long recordings at silence boundaries."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required for audio conversion but was not found on PATH.")
    duration = probe_duration_sec(audio_path)
    full_wav = tmp_dir / "full.wav"
    conv = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-i",
            str(audio_path),
            "-ar",
            "16000",
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(full_wav),
        ],
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    if conv.returncode != 0 or not full_wav.is_file():
        raise RuntimeError(f"ffmpeg conversion failed for {audio_path.name}: {conv.stderr[-400:].strip()}")

    if duration <= 0.0:
        duration = probe_duration_sec(full_wav)

    chunk_seconds = float(chunk_minutes * 60) if chunk_minutes > 0 else 0.0
    if chunk_seconds <= 0.0 or duration <= chunk_seconds:
        return [full_wav], duration

    silence_pts = _detect_silence_points(full_wav)
    ranges = _choose_chunk_ranges(duration, chunk_seconds, silence_pts)
    if len(ranges) <= 1:
        return [full_wav], duration

    chunks: list[Path] = []
    for idx, (st, en) in enumerate(ranges):
        out_chunk = tmp_dir / f"chunk_{idx:03d}.wav"
        res = subprocess.run(
            [
                ffmpeg,
                "-y",
                "-ss",
                f"{st:.3f}",
                "-to",
                f"{en:.3f}",
                "-i",
                str(full_wav),
                "-c",
                "copy",
                str(out_chunk),
            ],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        if res.returncode != 0 or not out_chunk.is_file():
            raise RuntimeError(f"ffmpeg chunk split failed ({idx}): {res.stderr[-300:].strip()}")
        chunks.append(out_chunk)
    return chunks, duration


def _find_vad_model(explicit: str | Path | None = None) -> Path | None:
    if explicit:
        p = Path(explicit).expanduser()
        return p if p.is_file() else None
    env_vad = os.environ.get("OBSIDIAN_MEM_VAD_MODEL")
    if env_vad:
        p = Path(env_vad).expanduser()
        return p if p.is_file() else None
    if DEFAULT_MODELS_DIR.is_dir():
        matches = sorted(DEFAULT_MODELS_DIR.glob("ggml-silero-*.bin"), reverse=True)
        if matches:
            return matches[0]
    return None


def transcribe_whisper_cpp(
    wav_path: Path,
    *,
    whisper_bin: str | None = None,
    model_path: str | Path | None = None,
    vad_model_path: str | Path | None = None,
    language: str = "id",
    threads: int = 6,
    prompt: str = "",
) -> tuple[str, str]:
    """Transcribe a single 16 kHz mono WAV via whisper-cli (whisper.cpp)."""
    binary = (
        whisper_bin
        or os.environ.get("OBSIDIAN_MEM_WHISPER_BIN")
        or shutil.which("whisper-cli")
        or shutil.which("whisper-cpp")
    )
    if not binary:
        raise RuntimeError(
            "whisper-cli not found. Install whisper-cpp or set OBSIDIAN_MEM_WHISPER_BIN."
        )
    model = Path(
        model_path
        or os.environ.get("OBSIDIAN_MEM_WHISPER_MODEL")
        or DEFAULT_WHISPER_MODEL
    ).expanduser()
    if not model.is_file():
        raise FileNotFoundError(
            f"Whisper GGML model not found at {model}. Set OBSIDIAN_MEM_WHISPER_MODEL or download the model."
        )

    out_prefix = wav_path.with_suffix("")
    cmd: list[str] = [
        binary,
        "-m",
        str(model),
        "-f",
        str(wav_path),
        "-l",
        language,
        "-t",
        str(max(1, int(threads))),
        "--no-timestamps",
        "-otxt",
        "-of",
        str(out_prefix),
    ]
    if prompt.strip():
        cmd.extend(["--prompt", prompt.strip()])
    vad = _find_vad_model(vad_model_path)
    if vad is not None:
        cmd.extend(
            [
                "--vad",
                "--vad-model",
                str(vad),
                "--vad-threshold",
                "0.50",
                "--vad-min-silence-duration-ms",
                "500",
            ]
        )

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600, check=False)
    txt_file = Path(f"{out_prefix}.txt")
    if proc.returncode != 0:
        raise RuntimeError(f"whisper-cli failed ({proc.returncode}): {proc.stderr[-500:].strip()}")
    if txt_file.is_file():
        text = txt_file.read_text(encoding="utf-8", errors="replace").strip()
    else:
        text = (proc.stdout or "").strip()
    return text, model.name


def _encode_multipart_form(
    fields: list[tuple[str, str]],
    file_field: tuple[str, str, str, bytes],
) -> tuple[bytes, str]:
    boundary = f"----oam-{hashlib.sha256(os.urandom(16)).hexdigest()[:24]}"
    parts: list[bytes] = []
    for name, val in fields:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{val}\r\n".encode("utf-8")
        )
    fname, ftype, field_name, content = file_field
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field_name}"; filename="{fname}"\r\n'
        f"Content-Type: {ftype}\r\n\r\n".encode("utf-8")
        + content
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def transcribe_openai_api(
    wav_path: Path,
    *,
    api_url: str,
    api_key: str,
    model: str = "whisper-1",
    language: str = "id",
    prompt: str = "",
) -> tuple[str, str]:
    """Transcribe a WAV chunk via any OpenAI-compatible /v1/audio/transcriptions endpoint."""
    fields = [("model", model), ("language", language)]
    if prompt.strip():
        fields.append(("prompt", prompt.strip()))
    body, content_type = _encode_multipart_form(
        fields,
        (wav_path.name, "audio/wav", "file", wav_path.read_bytes()),
    )
    req = urllib.request.Request(
        api_url,
        data=body,
        method="POST",
        headers={
            "Content-Type": content_type,
            "Authorization": f"Bearer {api_key}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"STT API HTTP {exc.code}: {detail}") from exc
    return str(data.get("text", "")).strip(), model


def summarize_with_ollama(
    transcript: str,
    *,
    base_url: str,
    model: str,
    kind: str,
) -> str:
    """Opt-in local Ollama analysis; always sets keep_alive=0 so RAM is freed immediately."""
    if not transcript.strip():
        return ""
    task_hint = (
        "Extract concise bullet points for key facts, decisions, and open action items from this meeting transcript."
        if kind == "meeting"
        else "Clean and summarize the main idea and any actionable next step from this voice memo."
    )
    prompt = (
        f"{task_hint}\n"
        "Preserve the original language. Do not invent facts not stated in the transcript.\n\n"
        f"Transcript:\n{transcript[:24000]}"
    )
    payload = json.dumps(
        {
            "model": model,
            "prompt": prompt,
            "stream": False,
            "keep_alive": 0,
        }
    ).encode("utf-8")
    url = f"{base_url.rstrip('/')}/api/generate"
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=300) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return str(data.get("response", "")).strip()


def _lookup_voice_ingest(store: MemoryStore, audio_sha: str) -> dict[str, Any] | None:
    vkey = store._vault_key()
    with contextlib.closing(store._connect_index()) as conn:
        row = conn.execute(
            "SELECT status, draft_rel_path, processed_at FROM voice_ingests WHERE vault_key = ? AND audio_sha256 = ?",
            (vkey, audio_sha),
        ).fetchone()
    if not row:
        return None
    return {"status": row[0], "draft_rel_path": row[1], "processed_at": row[2]}


def _record_voice_ingest(
    store: MemoryStore,
    *,
    audio_sha: str,
    filename: str,
    audio_path: Path,
    kind: str,
    duration_sec: float,
    stt_backend: str,
    stt_model: str,
    draft_rel_path: str | None,
    status: str,
    error: str | None = None,
) -> None:
    vkey = store._vault_key()
    now_iso = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with contextlib.closing(store._connect_index()) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO voice_ingests (
                vault_key, audio_sha256, filename, audio_path, kind, duration_sec,
                stt_backend, stt_model, draft_rel_path, status, error, processed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                vkey,
                audio_sha,
                filename,
                str(audio_path),
                kind,
                float(duration_sec),
                stt_backend,
                stt_model,
                draft_rel_path,
                status,
                error,
                now_iso,
            ),
        )
        conn.commit()


def _render_draft_markdown(
    *,
    draft_id: str,
    kind: str,
    audio_file: str,
    audio_sha: str,
    duration_sec: float,
    stt_backend: str,
    stt_model: str,
    secrets_redacted: int,
    created_at: str,
    transcript: str,
    ai_analysis: str = "",
) -> str:
    meta = {
        "id": draft_id,
        "status": "draft",
        "kind": kind,
        "source": "voice-draft",
        "audio_file": audio_file,
        "audio_sha256": audio_sha,
        "duration_sec": round(float(duration_sec), 2),
        "stt_backend": stt_backend,
        "stt_model": stt_model,
        "secrets_redacted": int(secrets_redacted),
        "created_at": created_at,
    }
    heading = "Meeting Recording Draft" if kind == "meeting" else "Voice Memo Draft"
    lines = [
        f"# {heading}: {audio_file}",
        "",
        "> Unreviewed draft (`source: voice-draft`). Isolated from `00_MEMORY_ROUTER.md` and active FTS5 search until reviewed and promoted.",
        "",
    ]
    if ai_analysis:
        lines.extend(
            [
                "## Optional AI Analysis (Unverified Draft)",
                ai_analysis,
                "",
            ]
        )
    lines.extend(
        [
            "## Verbatim Transcript",
            transcript or "*(no speech detected)*",
            "",
        ]
    )
    return dump_frontmatter(meta, "\n".join(lines))


def ingest_voice_directory(
    store: MemoryStore,
    voice_dir: Path | str,
    *,
    prefixes: tuple[str, ...] = DEFAULT_PREFIXES,
    backend: str = "whisper-cpp",
    whisper_bin: str | None = None,
    whisper_model: str | Path | None = None,
    vad_model: str | Path | None = None,
    api_url: str | None = None,
    api_key: str | None = None,
    api_model: str = "whisper-1",
    language: str = "id",
    threads: int = 6,
    chunk_minutes: int = 10,
    min_age_seconds: float = 5.0,
    summarize_ollama_url: str | None = None,
    summarize_ollama_model: str | None = None,
    force: bool = False,
    dry_run: bool = False,
    transcriber: Callable[[Path, str, str], tuple[str, float, str]] | None = None,
) -> dict[str, Any]:
    """Scan voice_dir for matching recordings, transcribe, redact secrets, and save isolated drafts."""
    vdir = Path(voice_dir).expanduser()
    report: dict[str, Any] = {
        "voice_dir": str(vdir),
        "scanned": 0,
        "processed": 0,
        "skipped": [],
        "errors": [],
        "drafts": [],
    }
    if not vdir.is_dir():
        return report

    vocab_prompt = build_vocabulary_prompt(store)
    store.drafts_dir.mkdir(parents=True, exist_ok=True) if not dry_run else None

    for path in sorted(vdir.iterdir()):
        if not path.is_file():
            continue
        report["scanned"] += 1
        kind = classify_voice_kind(path.name, prefixes=prefixes)
        if kind is None:
            report["skipped"].append({"file": path.name, "reason": "prefix_or_ext_filter"})
            continue
        if not is_file_stable(path, min_age_seconds=min_age_seconds):
            report["skipped"].append({"file": path.name, "reason": "unstable_or_syncing"})
            continue

        audio_sha = sha256_file(path)
        prev = _lookup_voice_ingest(store, audio_sha)
        if not force and prev and prev["status"] == "done":
            report["skipped"].append({"file": path.name, "reason": "already_ingested", "draft": prev["draft_rel_path"]})
            continue

        if dry_run:
            report["drafts"].append({"file": path.name, "kind": kind, "audio_sha256": audio_sha, "dry_run": True})
            continue

        try:
            if transcriber is not None:
                raw_text, duration_sec, model_used = transcriber(path, kind, vocab_prompt)
                backend_used = "custom"
            else:
                backend_used = backend
                with tempfile.TemporaryDirectory(prefix="oam-voice-") as tmp_str:
                    chunks, duration_sec = convert_and_chunk_audio(
                        path, Path(tmp_str), chunk_minutes=chunk_minutes
                    )
                    parts: list[str] = []
                    model_used = ""
                    for chunk in chunks:
                        if backend == "whisper-cpp":
                            text_part, model_used = transcribe_whisper_cpp(
                                chunk,
                                whisper_bin=whisper_bin,
                                model_path=whisper_model,
                                vad_model_path=vad_model,
                                language=language,
                                threads=threads,
                                prompt=vocab_prompt,
                            )
                        elif backend == "openai-api":
                            resolved_url = api_url or os.environ.get("OBSIDIAN_MEM_STT_API_URL", "")
                            resolved_key = api_key or os.environ.get("OBSIDIAN_MEM_STT_API_KEY", "")
                            if not resolved_url or not resolved_key:
                                raise RuntimeError(
                                    "openai-api backend requires --api-url/OBSIDIAN_MEM_STT_API_URL and OBSIDIAN_MEM_STT_API_KEY."
                                )
                            text_part, model_used = transcribe_openai_api(
                                chunk,
                                api_url=resolved_url,
                                api_key=resolved_key,
                                model=api_model,
                                language=language,
                                prompt=vocab_prompt,
                            )
                        else:
                            raise ValueError(f"Unsupported STT backend: {backend}")
                        if text_part:
                            parts.append(text_part)
                    raw_text = "\n\n".join(parts).strip()

            clean_transcript, red_count = redact_secrets(raw_text)
            ai_analysis = ""
            if summarize_ollama_url and summarize_ollama_model and clean_transcript:
                raw_summary = summarize_with_ollama(
                    clean_transcript,
                    base_url=summarize_ollama_url,
                    model=summarize_ollama_model,
                    kind=kind,
                )
                ai_analysis, sum_red = redact_secrets(raw_summary)
                red_count += sum_red

            stem_base = safe_filename(path.stem, prefix="").removesuffix(".md")
            draft_name = f"{today_iso()}_{stem_base}.md"
            draft_path = store.drafts_dir / draft_name
            if draft_path.exists():
                existing_meta, _ = parse_frontmatter(draft_path.read_text(encoding="utf-8", errors="replace"))
                if existing_meta.get("audio_sha256") != audio_sha:
                    draft_name = f"{today_iso()}_{stem_base}_{audio_sha[:8]}.md"
                    draft_path = store.drafts_dir / draft_name

            draft_id = slugify(draft_path.stem)
            created_at = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            content = _render_draft_markdown(
                draft_id=draft_id,
                kind=kind,
                audio_file=path.name,
                audio_sha=audio_sha,
                duration_sec=duration_sec,
                stt_backend=backend_used,
                stt_model=model_used,
                secrets_redacted=red_count,
                created_at=created_at,
                transcript=clean_transcript,
                ai_analysis=ai_analysis,
            )
            atomic_write_text(draft_path, content)
            rel_draft = f"{DRAFTS_DIRNAME}/{draft_name}"
            _record_voice_ingest(
                store,
                audio_sha=audio_sha,
                filename=path.name,
                audio_path=path,
                kind=kind,
                duration_sec=duration_sec,
                stt_backend=backend_used,
                stt_model=model_used,
                draft_rel_path=rel_draft,
                status="done",
            )
            report["processed"] += 1
            report["drafts"].append(
                {
                    "draft_id": draft_id,
                    "file": path.name,
                    "kind": kind,
                    "draft_rel_path": rel_draft,
                    "duration_sec": round(float(duration_sec), 2),
                    "secrets_redacted": red_count,
                    "stt_model": model_used,
                }
            )
        except Exception as exc:
            _record_voice_ingest(
                store,
                audio_sha=audio_sha,
                filename=path.name,
                audio_path=path,
                kind=kind,
                duration_sec=0.0,
                stt_backend=backend,
                stt_model="",
                draft_rel_path=None,
                status="error",
                error=str(exc),
            )
            report["errors"].append({"file": path.name, "error": str(exc)})

    return report
