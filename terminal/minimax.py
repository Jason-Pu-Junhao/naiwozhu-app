"""MiniMax HTTP synthesis shared by the webpage and voice asset generator."""
import json
import urllib.request

import config


def request_for(text):
    body = {
        "model": config.MINIMAX_MODEL,
        "text": text,
        "stream": False,
        "voice_setting": {"voice_id": config.MINIMAX_VOICE_ID,
                          "speed": 1.0, "vol": 1.0, "pitch": 0},
        # 直接要 16k 单声道 wav，正好是素材格式，省一层转码
        "audio_setting": {"sample_rate": config.SAMPLE_RATE,
                          "format": "wav", "channel": 1},
        "output_format": "hex",
    }
    return urllib.request.Request(
        config.MINIMAX_HOST + "/v1/t2a_v2",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + config.MINIMAX_API_KEY})

def synthesize(request, *, timeout):
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def wav_bytes(data):
    audio = bytes.fromhex(data["data"]["audio"])
    if not audio.startswith(b"RIFF") or audio[8:12] != b"WAVE":
        raise ValueError("MiniMax did not return WAV audio")
    return audio
