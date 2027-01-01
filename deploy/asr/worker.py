"""One Telegram Ogg/Opus message per Unix socket connection."""

import array
import subprocess
import sys

import sherpa_onnx


def main():
    audio = sys.stdin.buffer.read(2_000_001)
    if not 0 < len(audio) <= 2_000_000:
        return
    pcm = subprocess.check_output(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "ogg", "-i", "pipe:0",
         "-t", "60", "-ar", "16000", "-ac", "1", "-f", "f32le", "pipe:1"],
        input=audio,
    )
    samples = array.array("f", pcm)
    recognizer = sherpa_onnx.OfflineRecognizer.from_transducer(
        encoder="encoder.int8.onnx", decoder="decoder.int8.onnx",
        joiner="joiner.int8.onnx", tokens="tokens.txt", num_threads=1, sample_rate=16000,
    )
    parts = []
    while samples:
        # Ограничиваем пик памяти и делим по самой тихой паузе между 6 и 8 секундами.
        end = 8 * 16000
        if len(samples) > end:
            end = min(
                range(6 * 16000, end, 800),
                key=lambda i: sum(x*x for x in samples[i:i+800]),
            ) + 400
        stream = recognizer.create_stream()
        stream.accept_waveform(16000, samples[:end])
        del samples[:end]
        recognizer.decode_stream(stream)
        parts.append(stream.result.text.strip())
        del stream
    sys.stdout.buffer.write(" ".join(parts).strip().encode())


if __name__ == "__main__":
    main()
