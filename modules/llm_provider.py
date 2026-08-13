# -*- coding: utf-8 -*-
"""
LLM провайдеры: Gemini и KoboldCPP.
"""

import aiohttp
from typing import List, Dict, Optional, Tuple, Any

from .config import (
    KOBOLD_API_URL,
    GEMINI_MODEL,
    GEMINI_BASE_URL,
    MAX_OUTPUT_TOKENS,
    SYSTEM_PROMPT,
    MEMORY_TOOLS,
)
from .memory_manager import load_memory, add_fact, update_summary


class LLMProvider:
    """Базовый класс для LLM провайдеров."""
    
    async def generate(self, history: List[dict], user_id: int, user_name: str) -> Optional[str]:
        raise NotImplementedError


class KoboldProvider(LLMProvider):
    """KoboldCPP провайдер (локальный)."""
    
    async def generate(self, history: List[dict], user_id: int, user_name: str) -> Optional[str]:
        try:
            # Загружаем память
            memory_content = load_memory(user_id)
            system_prompt = SYSTEM_PROMPT
            if memory_content:
                system_prompt += f"\n\n--- Память о собеседнике ---\n{memory_content}"
            
            # Gemma 3 template
            prompt = f"<start_of_turn>system\n{system_prompt}<end_of_turn>\n"
            for item in history:
                role_tag = "user" if item["role"] == "user" else "model"
                prompt += f"<start_of_turn>{role_tag}\n{item['text']}<end_of_turn>\n"
            prompt += "<start_of_turn>model\n"
            
            payload = {
                "prompt": prompt,
                "max_context_length": 2048,
                "max_length": MAX_OUTPUT_TOKENS,
                "temperature": 0.7,
                "top_p": 0.9,
                "stop_sequence": ["<start_of_turn>", "<end_of_turn>", f"{user_name}:", "Me:"]
            }
            
            async with aiohttp.ClientSession() as session:
                async with session.post(KOBOLD_API_URL, json=payload) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        return data['results'][0]['text'].strip()
                    else:
                        print(f"Error from KoboldCPP: {resp.status}")
                        return None
        except Exception as e:
            print(f"Error querying KoboldCPP: {e}")
            return None


class GeminiProvider(LLMProvider):
    """Google Gemini провайдер с поддержкой function calling для памяти."""
    
    def __init__(self, api_key: str):
        self.api_key = api_key
    
    async def generate(self, history: List[dict], user_id: int, user_name: str) -> Optional[str]:
        try:
            # Загружаем память о пользователе
            memory_content = load_memory(user_id)
            system_prompt = SYSTEM_PROMPT
            if memory_content:
                system_prompt += f"\n\n--- Информация об этом собеседнике ---\n{memory_content}"
            
            # Формируем contents для Gemini
            contents = self._build_contents(history)
            if not contents:
                return "Нет сообщений в контексте."
            
            url = f"{GEMINI_BASE_URL}/{GEMINI_MODEL}:generateContent?key={self.api_key}"
            
            payload = {
                "contents": contents,
                "system_instruction": {"parts": [{"text": system_prompt}]},
                "tools": MEMORY_TOOLS,
                "generationConfig": {
                    "temperature": 0.8,
                    "maxOutputTokens": MAX_OUTPUT_TOKENS,
                    "stopSequences": [f"{user_name}:", "Me:"]
                }
            }
            
            async with aiohttp.ClientSession() as session:
                response_text = await self._call_with_function_handling(
                    session, url, payload, user_id
                )
                return response_text
                
        except Exception as e:
            print(f"Error querying Gemini: {e}")
            return None
    
    def _build_contents(self, history: List[dict]) -> List[dict]:
        """Построить contents массив с чередованием ролей."""
        contents = []
        for item in history:
            role = item["role"]
            
            # Gemini требует начинать с user
            if not contents and role == "model":
                continue
            
            # Объединяем последовательные сообщения с одной ролью
            if contents and contents[-1]["role"] == role:
                contents[-1]["parts"][0]["text"] += "\n" + item['text']
            else:
                contents.append({
                    "role": role,
                    "parts": [{"text": item['text']}]
                })
        
        return contents
    
    async def _call_with_function_handling(
        self, 
        session: aiohttp.ClientSession, 
        url: str, 
        payload: dict, 
        user_id: int,
        max_iterations: int = 3
    ) -> Optional[str]:
        """Вызов Gemini с обработкой function calls."""
        
        for iteration in range(max_iterations):
            async with session.post(url, json=payload) as resp:
                if resp.status != 200:
                    text = await resp.text()
                    print(f"Error from Gemini: {resp.status} - {text}")
                    return None
                
                data = await resp.json()
            
            if 'candidates' not in data or not data['candidates']:
                return "[Нет ответа от Gemini]"
            
            candidate = data['candidates'][0]
            
            if 'content' not in candidate or 'parts' not in candidate['content']:
                if 'finishReason' in candidate:
                    return f"[Заблокировано: {candidate['finishReason']}]"
                return "[Ошибка парсинга ответа]"
            
            parts = candidate['content']['parts']
            
            # Проверяем на function call
            for part in parts:
                if 'functionCall' in part:
                    func_call = part['functionCall']
                    func_name = func_call['name']
                    func_args = func_call.get('args', {})
                    
                    print(f"🔧 Function call: {func_name}({func_args})")
                    
                    # Выполняем функцию
                    result = self._execute_function(func_name, func_args, user_id)
                    
                    # Добавляем результат в контекст и продолжаем
                    payload["contents"].append({
                        "role": "model",
                        "parts": [{"functionCall": func_call}]
                    })
                    payload["contents"].append({
                        "role": "user",
                        "parts": [{"functionResponse": {
                            "name": func_name,
                            "response": {"result": result}
                        }}]
                    })
                    
                    # Продолжаем цикл для получения текстового ответа
                    break
            else:
                # Нет function call — возвращаем текст
                for part in parts:
                    if 'text' in part:
                        return part['text'].strip()
                return "[Пустой ответ]"
        
        return "[Превышен лимит function calls]"
    
    def _execute_function(self, name: str, args: dict, user_id: int) -> str:
        """Выполнить функцию памяти."""
        if name == "remember_fact":
            fact = args.get("fact", "")
            if fact:
                add_fact(user_id, fact)
                return f"Факт '{fact}' сохранён"
            return "Ошибка: пустой факт"
        
        elif name == "update_summary":
            summary = args.get("summary", "")
            if summary:
                update_summary(user_id, summary)
                return f"Саммари обновлено"
            return "Ошибка: пустое саммари"
        
        return f"Неизвестная функция: {name}"
