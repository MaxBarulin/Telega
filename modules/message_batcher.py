# -*- coding: utf-8 -*-
"""
Батчинг сообщений с debounce логикой.
Собирает быстрые последовательные сообщения в одно.
"""

import asyncio
from typing import Callable, Awaitable, List
from .config import DEBOUNCE_SECONDS


class MessageBatcher:
    """
    Собирает сообщения в буфер и вызывает callback через DEBOUNCE_SECONDS
    после последнего сообщения.
    """
    
    def __init__(self, on_batch_ready: Callable[[int, str, int], Awaitable[None]]):
        """
        Args:
            on_batch_ready: async callback(last_msg_id, combined_text, message_count)
        """
        self.pending: List[dict] = []
        self.timer_task: asyncio.Task = None
        self.on_batch_ready = on_batch_ready
    
    async def add_message(self, msg_id: int, text: str):
        """Добавить сообщение в буфер и перезапустить таймер ожидания."""
        if not text:
            return
            
        self.pending.append({"id": msg_id, "text": text})
        print(f"📥 Буфер: {len(self.pending)} сообщ. (ждём {DEBOUNCE_SECONDS}сек)")
        
        # Отменяем предыдущий таймер если есть
        if self.timer_task and not self.timer_task.done():
            self.timer_task.cancel()
            try:
                await self.timer_task
            except asyncio.CancelledError:
                pass
        
        # Запускаем новый таймер
        self.timer_task = asyncio.create_task(self._wait_and_process())
    
    async def _wait_and_process(self):
        """Ждём DEBOUNCE_SECONDS и обрабатываем накопленные сообщения."""
        try:
            await asyncio.sleep(DEBOUNCE_SECONDS)
            
            if self.pending:
                # Объединяем все сообщения
                combined_text = "\n".join(m["text"] for m in self.pending)
                last_id = self.pending[-1]["id"]
                count = len(self.pending)
                
                print(f"📦 Батч готов: {count} сообщений")
                self.pending = []
                
                await self.on_batch_ready(last_id, combined_text, count)
                
        except asyncio.CancelledError:
            # Таймер отменён — пришло новое сообщение
            pass
