"""运行一轮网页助手对话，通过标准输入输出传递 JSON。"""
import base64
import json
import sys
from contextlib import redirect_stdout

import assistant


def main():
    turn = json.load(sys.stdin)
    if turn.get("operation") == "asr":
        import cloud_asr

        configured = cloud_asr.configured()
        text = None
        if configured:
            pcm = memoryview(base64.b64decode(turn["pcm"], validate=True))
            with redirect_stdout(sys.stderr):
                text = cloud_asr.transcribe(pcm)
        json.dump({"configured": configured, "text": text}, sys.stdout, ensure_ascii=True)
        return

    if turn.get("operation") == "tts":
        import minimax

        if not assistant.config.MINIMAX_API_KEY:
            raise ValueError("MiniMax API key is missing")
        data = minimax.synthesize(minimax.request_for(turn["text"]), timeout=25)
        if (data.get("base_resp") or {}).get("status_code") != 0:
            raise ValueError("MiniMax synthesis failed")
        sys.stdout.buffer.write(minimax.wav_bytes(data))
        return

    replies = []

    def reply(message, *, fallback_missing=False):
        replies.append(message)

    assistant._emit_reply = reply
    assistant._pending.update(turn["state"].get("pending", {}))
    assistant._last_write.update(turn["state"].get("last_write", {}))
    assistant._history.extend(turn["state"].get("history", []))
    with redirect_stdout(sys.stderr):
        assistant.turn(turn["text"])

    json.dump({"replies": replies, "tts": bool(assistant.config.MINIMAX_API_KEY), "state": {"pending": assistant._pending,
                                            "last_write": assistant._last_write,
                                            "history": list(assistant._history)}},
              sys.stdout, ensure_ascii=True)


if __name__ == "__main__":
    main()
