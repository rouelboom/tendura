"""Распознавание голосовых отчётов через локальный сокет Vosk."""

import asyncio
from pathlib import Path

from telegram import Voice

ASR_SOCKET = Path("/run/tendura-asr.sock")


async def transcribe(voice: Voice) -> str:
    async with asyncio.timeout(55):
        audio = await voice.get_file()
        data = await audio.download_as_bytearray()
        if len(data) > 2_000_000:
            raise ValueError("Слишком большая запись")
        reader, writer = await asyncio.open_unix_connection(ASR_SOCKET)
        try:
            writer.write(data)
            await writer.drain()
            writer.write_eof()
            text = (await reader.read()).decode().strip()
        finally:
            writer.close()
            await writer.wait_closed()
        if not 0 < len(text) <= 3000:
            raise ValueError("Нет подходящего текста отчёта")
        return text
