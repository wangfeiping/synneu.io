"""本地语音服务：OpenAI 兼容的 STT / TTS 接口，后端为 sherpa-onnx（CPU）。

  POST /v1/audio/transcriptions   SenseVoice（中/英/日/韩/粤，带标点）
  POST /v1/audio/speech           Kokoro 多语言 v1.1（中英混读），response_format=pcm 时按句流式返回
  GET  /voices                    说话人编号说明
  GET  /health

接口与 OpenAI 保持一致，所以 LiveKit Agents 的 openai 插件可以直接用；
以后换成 GPU 上更好的模型（CosyVoice 等），只要提供同样的接口即可。
"""

import asyncio
import io
import logging
import os
import threading
import time

import numpy as np
import sherpa_onnx
import soundfile as sf
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

import words

log = logging.getLogger("speech")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

MODELS_DIR = os.environ.get("MODELS_DIR", "/models")
NUM_THREADS = int(os.environ.get("NUM_THREADS", "8"))
DEFAULT_SID = int(os.environ.get("TTS_SPEAKER_ID", "50"))
STT_DIR = os.environ.get(
    "STT_MODEL_DIR", f"{MODELS_DIR}/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09"
)
TTS_DIR = os.environ.get("TTS_MODEL_DIR", f"{MODELS_DIR}/kokoro-multi-lang-v1_1")


def _load_stt() -> sherpa_onnx.OfflineRecognizer:
    return sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=f"{STT_DIR}/model.int8.onnx",
        tokens=f"{STT_DIR}/tokens.txt",
        num_threads=NUM_THREADS,
        language="auto",
        use_itn=True,
    )


def _load_tts() -> sherpa_onnx.OfflineTts:
    kokoro = sherpa_onnx.OfflineTtsKokoroModelConfig(
        model=f"{TTS_DIR}/model.onnx",
        voices=f"{TTS_DIR}/voices.bin",
        tokens=f"{TTS_DIR}/tokens.txt",
        lexicon=f"{TTS_DIR}/lexicon-us-en.txt,{words.BRANDS},{TTS_DIR}/lexicon-zh.txt",
        data_dir=f"{TTS_DIR}/espeak-ng-data",
        dict_dir=f"{TTS_DIR}/dict",
    )
    cfg = sherpa_onnx.OfflineTtsConfig(
        model=sherpa_onnx.OfflineTtsModelConfig(kokoro=kokoro, num_threads=NUM_THREADS),
        rule_fsts=f"{TTS_DIR}/date-zh.fst,{TTS_DIR}/number-zh.fst,{TTS_DIR}/phone-zh.fst",
        max_num_sentences=1,  # 每合成一句回调一次 → 流式首包更快
    )
    if not cfg.validate():
        raise RuntimeError("invalid TTS config")
    return sherpa_onnx.OfflineTts(cfg)


t0 = time.time()
stt = _load_stt()
tts = _load_tts()
spell = words.Speller(words.load(f"{TTS_DIR}/lexicon-us-en.txt", words.BRANDS))
TTS_SR = tts.sample_rate
log.info("models loaded in %.1fs (tts sample_rate=%d, speakers=%d)", time.time() - t0, TTS_SR, tts.num_speakers)

# sherpa-onnx 的单个实例不保证并发安全；单人单 AI 场景串行即可。
_stt_lock = threading.Lock()
_tts_lock = threading.Lock()

app = FastAPI(title="synneu speech")


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/v1/models")
def models():
    return {"object": "list", "data": [{"id": "sense-voice", "object": "model"}, {"id": "kokoro", "object": "model"}]}


@app.get("/voices")
def voices():
    return {
        "num_speakers": tts.num_speakers,
        "default": DEFAULT_SID,
        "ranges": {"0-2": "英文女声", "3-57": "中文女声 zf_*", "58-102": "中文男声 zm_*"},
        "usage": "请求的 voice 字段填编号（如 \"50\"），非数字则用默认说话人",
    }


# ── STT ───────────────────────────────────────────────────────────────


def _transcribe(data: bytes) -> str:
    samples, sr = sf.read(io.BytesIO(data), dtype="float32", always_2d=True)
    samples = samples.mean(axis=1)  # 混成单声道
    with _stt_lock:
        stream = stt.create_stream()
        stream.accept_waveform(sr, samples)
        stt.decode_stream(stream)
        return stream.result.text.strip()


@app.post("/v1/audio/transcriptions")
async def transcriptions(
    file: UploadFile = File(...),
    model: str = Form("sense-voice"),
    language: str | None = Form(None),
    response_format: str = Form("json"),
):
    data = await file.read()
    t = time.time()
    try:
        text = await asyncio.to_thread(_transcribe, data)
    except Exception as e:  # 音频格式不对等
        raise HTTPException(400, f"cannot decode audio: {e}") from e
    log.info("stt %.0fms: %s", (time.time() - t) * 1000, text)
    if response_format == "text":
        return Response(text, media_type="text/plain")
    return {"text": text}


# ── TTS ───────────────────────────────────────────────────────────────


class SpeechRequest(BaseModel):
    input: str
    model: str = "kokoro"
    voice: str = ""
    speed: float = 1.0
    response_format: str = "pcm"


def _sid(voice: str) -> int:
    return int(voice) if voice.strip().isdigit() else DEFAULT_SID


def _to_pcm16(samples) -> bytes:
    a = np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0)
    return (a * 32767).astype("<i2").tobytes()


@app.post("/v1/audio/speech")
async def speech(req: SpeechRequest):
    text = spell(req.input.strip())      # 词典里没有的英文词换成念得出来的写法，不然会整个跳过
    if not text:
        raise HTTPException(400, "empty input")
    sid, speed = _sid(req.voice), req.speed or 1.0

    if req.response_format != "pcm":
        # 非流式：整段合成后返回 wav
        def run():
            with _tts_lock:
                return tts.generate(text, sid=sid, speed=speed)

        audio = await asyncio.to_thread(run)
        buf = io.BytesIO()
        sf.write(buf, np.asarray(audio.samples, dtype=np.float32), audio.sample_rate, format="WAV", subtype="PCM_16")
        return Response(buf.getvalue(), media_type="audio/wav")

    # 流式：原始 PCM s16le / 24kHz / 单声道，每合成完一句推送一次
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[bytes | None] = asyncio.Queue()
    cancelled = threading.Event()
    t = time.time()
    first = [True]

    def on_chunk(samples, _progress) -> int:
        if first[0]:
            first[0] = False
            log.info("tts first chunk %.0fms", (time.time() - t) * 1000)
        loop.call_soon_threadsafe(queue.put_nowait, _to_pcm16(samples))
        return 0 if cancelled.is_set() else 1

    def run():
        try:
            with _tts_lock:
                if not cancelled.is_set():
                    tts.generate(text, sid=sid, speed=speed, callback=on_chunk)
        except Exception:
            log.exception("tts failed")
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    threading.Thread(target=run, daemon=True).start()

    async def body():
        try:
            while (chunk := await queue.get()) is not None:
                yield chunk
        finally:
            cancelled.set()  # 客户端断开（用户打断）→ 尽快停止合成

    log.info("tts sid=%d: %s", sid, text)
    return StreamingResponse(body(), media_type="audio/pcm", headers={"X-Sample-Rate": str(TTS_SR)})


@app.exception_handler(Exception)
async def on_error(_req, exc):
    log.exception("unhandled")
    return JSONResponse({"error": str(exc)}, status_code=500)
