"""Распознавание голосовых сообщений Telegram для David.

Конвейер: скачать голосовое (getFile) -> ffmpeg в WAV 16k mono -> Whisper.
Поддержаны обе библиотеки: faster-whisper (рекомендуется) и openai-whisper.
"""

import json
import os
import subprocess
import tempfile
import urllib.parse
import urllib.request

WHISPER_MODEL = "base"    # tiny / base / small / medium / large  -- поставь ту же, что уже скачана у тебя
WHISPER_LANGUAGE = "ru"    # None = автоопределение

BASE_URL = "https://api.telegram.org/bot"
FILE_URL = "https://api.telegram.org/file/bot"
MODEL = None  # синглтон, грузим один раз при первом голосовом


def _get_file_path(token, file_id):
    url = BASE_URL + token + "/getFile"
    data = urllib.parse.urlencode({"file_id": file_id}).encode("utf-8")
    req = urllib.request.Request(url, data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        obj = json.loads(resp.read().decode("utf-8"))
    if not obj.get("ok") or "result" not in obj:
        raise RuntimeError("getFile failed: " + str(obj))
    return obj["result"].get("file_path")


def _download(token, file_path):
    url = FILE_URL + token + "/" + file_path
    req = urllib.request.Request(url, headers={"User-Agent": "david-voice"})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.read()
    except Exception as e:
        raise RuntimeError("DOWNLOAD " + url + " -> " + repr(e)) from e


def _to_wav(raw_bytes, src_suffix, out_path):
    with tempfile.NamedTemporaryFile(suffix=src_suffix, delete=False) as f:
        f.write(raw_bytes)
        src = f.name
    try:
        cmd = ["ffmpeg", "-y", "-i", src,
               "-ar", "16000", "-ac", "1", "-f", "wav", out_path]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError("ffmpeg: " + (proc.stderr or "").strip()[-500:])
    finally:
        try:
            os.unlink(src)
        except OSError:
            pass


def _load_model():
    global MODEL
    if MODEL is not None:
        return MODEL

    # 1) faster-whisper
    try:
        from faster_whisper import WhisperModel
        MODEL = ("faster", WhisperModel(WHISPER_MODEL, compute_type="int8"))
        return MODEL
    except Exception:
        pass

    # 2) openai-whisper
    try:
        import whisper
        MODEL = ("openai", whisper.load_model(WHISPER_MODEL))
        return MODEL
    except Exception as e:
        raise RuntimeError(
            "Не установлена ни faster-whisper, ни openai-whisper. "
            "Выполни: pip install faster-whisper"
        ) from e


def _transcribe_file(wav_path):
    kind, m = _load_model()
    if kind == "faster":
        segments, _info = m.transcribe(wav_path, language=WHISPER_LANGUAGE)
        return " ".join(s.text.strip() for s in segments).strip()
    result = m.transcribe(
        wav_path,
        language=WHISPER_LANGUAGE,
        temperature=0.0,
        condition_on_previous_text=False,
        fp16=False,
        initial_prompt="Это речь на русском языке: команда или описание задачи.",
    )
    return (result or {}).get("text", "").strip()


def transcribe_voice(voice, token):
    """voice  dict msg['voice']; token  токен бота. Возвращает текст."""
    file_id = voice.get("file_id") if isinstance(voice, dict) else str(voice)
    if not file_id:
        raise RuntimeError("нет file_id в голосовом сообщении")

    file_path = _get_file_path(token, file_id)
    raw = _download(token, file_path)

    suffix = os.path.splitext(file_path)[1] or ".ogg"
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
        wav_path = f.name

    try:
        _to_wav(raw, suffix, wav_path)
        text = _transcribe_file(wav_path)
        if not text:
            raise RuntimeError("Whisper вернул пустой текст")
        return text
    finally:
        try:
            os.unlink(wav_path)
        except OSError:
            pass