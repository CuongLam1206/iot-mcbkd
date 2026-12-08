"""OpenAI-compatible chat orchestration and safe device tools."""
import json
import logging
import os
import re
from datetime import datetime, timedelta
from typing import Callable

import requests

from app.core.timezone_utils import create_vietnam_datetime, get_current_vietnam_time, convert_from_vietnam_time
from app.services.status_service import StatusService
from app.services.threshold_service import ThresholdService

logger = logging.getLogger(__name__)


class ChatConfigurationError(RuntimeError):
    pass


class ChatService:
    DEFAULT_API_BASE_URL = "https://mux.aiteamxg.io.vn/v1"
    MODEL = "mux-quality"
    MAX_TOOL_TURNS = 4
    REQUEST_TIMEOUT = 30

    def __init__(self, client=None, database=None, led_service=None, now: Callable = get_current_vietnam_time):
        # `client` remains injectable for deterministic tests; production uses requests.
        self.client = client
        if database is None:
            from app.core.database import DatabaseManager
            database = DatabaseManager()
        if led_service is None:
            from app.services.led_control_service import LEDControlService
            led_service = LEDControlService()
        self.database = database
        self.led_service = led_service
        self.now = now

    @staticmethod
    def tools():
        return [
            {"type": "function", "function": {"name": "control_relay", "description": "Control one LED relay when the user explicitly asks to turn a specific LED on or off. Do not call this for vague or unrelated requests.", "parameters": {"type": "object", "properties": {"led_id": {"type": "string", "enum": ["LED1", "LED2", "LED3", "LED4"]}, "action": {"type": "string", "enum": ["ON", "OFF"]}}, "required": ["led_id", "action"], "additionalProperties": False}}},
            {"type": "function", "function": {"name": "get_current_status", "description": "Read current sensors and LED states.", "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False}}},
            {"type": "function", "function": {"name": "get_sensor_stats", "description": "Get sensor statistics for today, 7d, 30d, or a custom VN date range.", "parameters": {"type": "object", "properties": {"period": {"type": "string", "enum": ["today", "7d", "30d", "custom"]}, "start": {"type": ["string", "null"]}, "end": {"type": ["string", "null"]}}, "required": ["period", "start", "end"], "additionalProperties": False}}},
            {"type": "function", "function": {"name": "get_alerts", "description": "Get current sensor threshold alerts.", "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False}}},
        ]

    def _serialize(self, value):
        if isinstance(value, datetime):
            return value.isoformat()
        return str(value)

    def _range(self, args):
        period = args.get("period")
        now = self.now()
        if period == "today":
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        elif period == "7d":
            start = now - timedelta(days=7)
        elif period == "30d":
            start = now - timedelta(days=30)
        elif period == "custom":
            try:
                for key in ('start', 'end'):
                    datetime.strptime(args[key], '%Y-%m-%d')
                start = create_vietnam_datetime(*[int(x) for x in args["start"].split("-")])
                end = create_vietnam_datetime(*[int(x) for x in args["end"].split("-")], hour=23, minute=59, second=59, microsecond=999999)
            except (KeyError, TypeError, ValueError):
                raise ValueError("custom requires start/end in YYYY-MM-DD")
            if start > end:
                raise ValueError('start must not be after end')
            return start, end
        else:
            raise ValueError("period must be today, 7d, 30d, or custom")
        return start, now

    def _latest(self):
        if getattr(self.led_service, 'blynk', None) is not None:
            data = self.led_service.blynk.get_sensor_data()
            if data.get('errors') or all(data.get(field) is None for field in ('temperature', 'humidity', 'light')):
                raise RuntimeError('Blynk sensor data unavailable')
            return data
        if self.database.collection is None:
            raise RuntimeError('MongoDB unavailable')
        return self.database.collection.find_one(sort=[('timestamp', -1)]) or {}

    def execute_tool(self, name, args):
        if not isinstance(args, dict):
            raise ValueError("tool input must be an object")
        if name in ('get_current_status', 'get_alerts') and set(args):
            raise ValueError('unexpected tool arguments')
        if name == 'get_sensor_stats' and (set(args) != {'period', 'start', 'end'} or (args.get('period') != 'custom' and (args.get('start') is not None or args.get('end') is not None))):
            raise ValueError('invalid statistics arguments')
        if name == 'control_relay':
            if getattr(self.led_service, 'blynk', None) is None:
                raise ValueError('Chat control requires Blynk mode')
            if set(args) != {'led_id', 'action'} or args['led_id'] not in ('LED1', 'LED2', 'LED3', 'LED4') or args['action'] not in ('ON', 'OFF'):
                raise ValueError('invalid LED command')
            result = self.led_service.send_led_command(args['led_id'], args['action'], source='chat')
            if not isinstance(result, dict) or result.get('accepted') is not True:
                raise RuntimeError('LED command was not accepted')
            return result
        if name == "get_current_status":
            latest = self._latest()
            return {"sensors": latest, "led_states": self.led_service.get_led_status()}
        if name == "get_sensor_stats":
            if getattr(self.database, 'collection', None) is None:
                raise RuntimeError('MongoDB unavailable')
            start, end = self._range(args)
            rows = self.database.collection.find({'timestamp': {'$gte': convert_from_vietnam_time(start), '$lte': convert_from_vietnam_time(end)}}).sort('timestamp', 1)
            if rows is None:
                raise RuntimeError('sensor statistics unavailable')
            rows = list(rows)
            numeric = {field: [float(row[field]) for row in rows if isinstance(row.get(field), (int, float))] for field in ("temperature", "humidity", "light")}
            return {"period": args["period"], "start": start, "end": end, "count": len(rows), "stats": {field: {"min": min(vals), "max": max(vals), "avg": sum(vals) / len(vals)} if vals else {"min": None, "max": None, "avg": None} for field, vals in numeric.items()}}
        if name == "get_alerts":
            latest = self._latest()
            statuses = StatusService.get_sensor_statuses(latest.get("temperature"), latest.get("humidity"), latest.get("light")) if latest else {}
            return {"alerts": {key: value for key, value in statuses.items() if value.get('status') != 'bình thường'}, "thresholds": ThresholdService.get_thresholds()}
        raise ValueError("unknown tool")

    def _parse_stream(self, response):
        """Collect OpenAI-compatible SSE deltas into one assistant message."""
        chunks = []
        if hasattr(response, "iter_lines"):
            chunks = response.iter_lines(decode_unicode=True)
        elif isinstance(getattr(response, "text", None), str):
            chunks = response.text.splitlines()
        else:
            raise RuntimeError("Mux returned an invalid streaming response")

        content_parts = []
        calls = {}
        saw_data = False
        finished = False
        for raw_line in chunks:
            if isinstance(raw_line, bytes):
                raw_line = raw_line.decode("utf-8", errors="replace")
            line = raw_line.strip() if isinstance(raw_line, str) else ""
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                finished = True
                break
            try:
                event = json.loads(payload)
            except (TypeError, ValueError):
                raise RuntimeError("Mux returned an invalid streaming response") from None
            if not isinstance(event, dict):
                raise RuntimeError("Mux returned an invalid streaming response")
            if event.get("error"):
                raise RuntimeError("Mux returned a streaming error")
            choices = event.get("choices")
            if not isinstance(choices, list) or not choices:
                continue
            choice = choices[0]
            if not isinstance(choice, dict):
                raise RuntimeError("Mux returned an invalid streaming response")
            if choice.get("finish_reason") == "stop":
                finished = True
            delta = choice.get("delta") or {}
            if not isinstance(delta, dict):
                raise RuntimeError("Mux returned an invalid streaming response")
            saw_data = True
            text = delta.get("content")
            if isinstance(text, str):
                content_parts.append(text)
            for call in delta.get("tool_calls") or []:
                if not isinstance(call, dict):
                    raise RuntimeError("Mux returned an invalid streaming response")
                index = call.get("index", 0)
                if not isinstance(index, int):
                    raise RuntimeError("Mux returned an invalid streaming response")
                item = calls.setdefault(index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                if isinstance(call.get("id"), str):
                    item["id"] += call["id"]
                if call.get("type"):
                    item["type"] = call["type"]
                function = call.get("function") or {}
                if not isinstance(function, dict):
                    raise RuntimeError("Mux returned an invalid streaming response")
                if isinstance(function.get("name"), str):
                    item["function"]["name"] += function["name"]
                if isinstance(function.get("arguments"), str):
                    item["function"]["arguments"] += function["arguments"]

        if not saw_data and finished:
            return {"content": None, "tool_calls": []}
        content = "".join(content_parts)
        tool_calls = [calls[index] for index in sorted(calls)]
        if not finished:
            raise RuntimeError("Mux returned an incomplete streaming response")
        if not (content.strip() or tool_calls):
            return {"content": None, "tool_calls": []}
        return {"content": content or None,
                "tool_calls": tool_calls}

    def _request(self, messages, api_key, base_url, model, stream=False):
        payload = {"model": model, "messages": messages, "tools": self.tools(), "tool_choice": "auto"}
        if stream:
            payload["stream"] = True
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        if self.client is not None:
            response = self.client.post(f"{base_url.rstrip('/')}/chat/completions", headers=headers, json=payload, timeout=self.REQUEST_TIMEOUT, stream=stream)
        else:
            response = requests.post(f"{base_url.rstrip('/')}/chat/completions", headers=headers, json=payload, timeout=self.REQUEST_TIMEOUT, stream=stream)
        response.raise_for_status()
        if stream:
            return self._parse_stream(response)
        data = response.json()
        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict) or not isinstance(choices[0].get("message"), dict):
            raise RuntimeError("Mux returned an invalid chat response")
        return choices[0]["message"]

    def chat(self, user_message: str, history=None, led_names=None):
        api_key = os.getenv("MUX_API_KEY", "").strip()
        if not api_key:
            raise ChatConfigurationError("MUX_API_KEY is not configured")
        # Resolve explicit commands before invoking the model, using only the
        # mapping supplied for this request and rejecting ambiguous names.
        match = re.fullmatch(r'\s*(bật|tắt)\s+(.+?)\s*[.!]?\s*', user_message, re.IGNORECASE)
        if match:
            verb, target = match.groups()
            normalize = lambda value: ' '.join(value.casefold().split())
            target = normalize(target)
            mapping = led_names if isinstance(led_names, dict) else {}
            matches = []
            for number in range(1, 5):
                led_id = f'LED{number}'
                aliases = {f'led{number}', f'led {number}', f'đèn led {number}', f'đèn led{number}'}
                name = mapping.get(led_id)
                if isinstance(name, str) and 0 < len(name.strip()) <= 32:
                    aliases.add(normalize(name))
                if target in aliases:
                    matches.append(led_id)
            if len(matches) > 1:
                return {'message': 'Tên đèn bị trùng. Hãy đổi tên khác nhau hoặc dùng mã LED 1–4.'}
            if len(matches) == 1:
                led_id = matches[0]
                action = 'ON' if verb.casefold() == 'bật' else 'OFF'
                try:
                    result = self.execute_tool('control_relay', {'led_id': led_id, 'action': action})
                except (ValueError, TypeError, RuntimeError):
                    return {'message': 'Không thể gửi lệnh điều khiển LED. Hãy kiểm tra chế độ Blynk và thử lại.'}
                history_note = '' if result.get('history_saved') else ' Không lưu được lịch sử lệnh.'
                return {'message': f'Blynk đã nhận lệnh {verb.casefold()} {led_id}; chưa xác nhận thiết bị đã đổi trạng thái.{history_note}'}
        base_url = os.getenv("MUX_API_BASE_URL", self.DEFAULT_API_BASE_URL).strip()
        model = os.getenv("MUX_MODEL", self.MODEL).strip()
        messages = list(history or []) + [{"role": "user", "content": user_message}]
        for turn in range(self.MAX_TOOL_TURNS + 1):
            try:
                assistant = self._request(messages, api_key, base_url, model)
                # Some Mux routes return HTTP 200 with a null non-streaming content.
                # Retry exactly once as SSE before treating it as an empty response.
                if not (assistant.get("tool_calls") or (isinstance(assistant.get("content"), str) and assistant["content"].strip())):
                    assistant = self._request(messages, api_key, base_url, model, stream=True)
            except ChatConfigurationError:
                raise
            except requests.exceptions.RequestException as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                logger.warning("Mux request failed (%s, status=%s)", type(exc).__name__, status)
                raise RuntimeError("Mux chat request failed") from None
            except Exception as exc:
                logger.warning("Mux response handling failed (%s)", type(exc).__name__)
                raise RuntimeError("Mux chat request failed") from None
            content = assistant.get("content")
            calls = assistant.get("tool_calls") or []
            if not isinstance(calls, list):
                raise RuntimeError("Mux returned an invalid chat response")
            if not calls:
                if not isinstance(content, str) or not content.strip():
                    raise RuntimeError("Mux could not provide a non-empty chat response")
                return {"message": content}
            if turn == self.MAX_TOOL_TURNS:
                raise RuntimeError("chat tool loop limit reached")
            if any(not isinstance(call, dict) or not isinstance(call.get("id"), str) or not call["id"] or call.get("type") != "function" or not isinstance(call.get("function"), dict) for call in calls):
                raise RuntimeError("Mux returned an invalid tool response")
            # Device control is only allowed for a single explicit tool call; do not
            # let a model request drive a sequence of physical side effects.
            control_calls = [call for call in calls if call['function'].get('name') == 'control_relay']
            if control_calls:
                if turn != 0:
                    return {"message": "Vui lòng gửi lại lệnh điều khiển LED trực tiếp."}
                if len(calls) != 1:
                    return {"message": "Vui lòng yêu cầu bật hoặc tắt từng đèn một."}
                try:
                    raw_args = control_calls[0]['function'].get('arguments')
                    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    # Never trust chat history or model output as authorization for a physical command.
                    if not isinstance(args, dict):
                        raise ValueError('invalid command')
                    led_id, action = args.get('led_id'), args.get('action')
                    verb = 'bật' if action == 'ON' else 'tắt' if action == 'OFF' else None
                    if not verb or led_id not in ('LED1', 'LED2', 'LED3', 'LED4'):
                        raise ValueError('invalid command')
                    explicit = re.fullmatch(rf'\s*{verb}\s+(?:đèn\s+)?led\s*{led_id[-1]}\s*[.!]?\s*', user_message, re.IGNORECASE)
                    if not explicit:
                        return {"message": "Để điều khiển, hãy gửi lệnh rõ ràng như ‘bật LED 1’ hoặc ‘tắt LED 2’."}
                    result = self.execute_tool('control_relay', args)
                except (ValueError, TypeError, RuntimeError):
                    return {"message": "Không thể gửi lệnh điều khiển LED. Hãy kiểm tra chế độ Blynk và thử lại."}
                verb = 'bật' if args['action'] == 'ON' else 'tắt'
                history_note = '' if result.get('history_saved') else ' Không lưu được lịch sử lệnh.'
                return {"message": f"Blynk đã nhận lệnh {verb} {args['led_id']}; chưa xác nhận thiết bị đã đổi trạng thái.{history_note}"}
            messages.append({"role": "assistant", "content": content, "tool_calls": calls})
            for call in calls:
                try:
                    function = call.get("function") if isinstance(call, dict) else None
                    name = function.get("name") if isinstance(function, dict) else None
                    raw_args = function.get("arguments") if isinstance(function, dict) else None
                    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    if not isinstance(args, dict) or not isinstance(call.get("id"), str) or not call["id"]:
                        raise ValueError("invalid tool call")
                    result = self.execute_tool(name, args)
                    result_text = json.dumps(result, default=self._serialize)
                except Exception:
                    result_text = "Tool unavailable or invalid input"
                messages.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": result_text})
        raise RuntimeError("chat tool loop limit reached")
