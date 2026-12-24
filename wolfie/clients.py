"""Bounded HTTP clients. Error strings never contain URLs, credentials or bodies."""

import json
import math
import os
import time
import urllib.error
import urllib.request
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from http.client import HTTPException
from urllib.parse import urlsplit

from .formatting import open_fence, split

# Experiential catalog list prices, USD per million tokens. V4 Flash's free
# promotion still stamps usage.cost, so reserve its paid list price as the
# fallback and settle the reported actual cost (normally zero) after each call.
MODEL = 'deepseek-v4-flash'
DEFAULT_BASE = 'https://api.experientiallabs.ai/v1'
DEFAULT_PROVIDER_NAME = 'Experiential Labs'
API_FORMATS = ('responses', 'chat_completions')
PRICES = {MODEL: (0.042, 0.085)}


class ServiceError(Exception):
    def __init__(self, message, *, code=None, retry_after=None, status=None):
        super().__init__(message)
        self.code = code
        # HTTP status, when the service answered with an error.
        self.status = status
        # Seconds a 429 asked us to wait, when the service said.
        self.retry_after = retry_after


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ServiceError('Unexpected service redirect')


def post_json(url: str, payload: dict, headers=None, timeout=45):
    request = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                     headers={'Content-Type': 'application/json', **(headers or {})})
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            raw = response.read(2_000_001)
            if len(raw) > 2_000_000:
                raise ServiceError('Service response too large')
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ServiceError('Invalid service response')
            return result
    except urllib.error.HTTPError as exc:
        code = exc.code
        reason = retry_after = None
        try:
            # Classify known failures without exposing provider bodies or credentials.
            raw = exc.read(8193)
            if code in (402, 429) and len(raw) <= 8192:
                body = json.loads(raw)
                error, parameters = body.get('error'), body.get('parameters')
                if isinstance(error, dict) and error.get('code') == 'insufficient_quota':
                    reason = 'insufficient_quota'
                wait = parameters.get('retry_after') if isinstance(parameters, dict) else None
                if code == 429 and type(wait) is int and wait >= 0:
                    retry_after = wait
        except (OSError, ValueError, AttributeError, HTTPException):
            pass
        finally:
            exc.close()
        raise ServiceError(f'Service HTTP {code}', code=reason, retry_after=retry_after,
                           status=code) from None
    except (OSError, ValueError, HTTPException):
        raise ServiceError('Service request failed or returned invalid JSON') from None


def _parse_non_negative_float(name: str, raw: str):
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f'{name} must be a non-negative finite number') from None
    if not math.isfinite(value) or value < 0:
        raise ValueError(f'{name} must be a non-negative finite number')
    return value


def _parse_bool(name: str, raw: str):
    normalized = raw.strip().casefold()
    if normalized in ('1', 'true', 'yes', 'on'):
        return True
    if normalized in ('0', 'false', 'no', 'off'):
        return False
    raise ValueError(f'{name} must be a boolean (1/0, true/false)')


def _validate_base_url(base: str):
    cleaned = base.strip().rstrip('/')
    parsed = urlsplit(cleaned)
    if (parsed.scheme not in ('https', 'http') or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise ValueError('Invalid LLM base URL configuration')
    return cleaned


class ModelClient:
    def __init__(self, key: str, base=DEFAULT_BASE, *, model: str = MODEL,
                 api_format: str = 'responses',
                 input_price_per_m: float | None = None,
                 output_price_per_m: float | None = None,
                 require_reported_cost: bool | None = None,
                 provider_name: str | None = None):
        if api_format not in API_FORMATS:
            raise ValueError('Unsupported LLM API format')
        self.key = key
        self.base = _validate_base_url(base)
        self.model = model.strip()
        if not self.model:
            raise ValueError('Model identifier must not be empty')
        self.api_format = api_format
        self.prices = dict(PRICES)
        if (input_price_per_m is None) != (output_price_per_m is None):
            raise ValueError('Both input and output prices must be provided together')
        if input_price_per_m is not None and output_price_per_m is not None:
            for value in (input_price_per_m, output_price_per_m):
                if not math.isfinite(value) or value < 0:
                    raise ValueError('Model prices must be non-negative finite numbers')
            self.prices[self.model] = (float(input_price_per_m), float(output_price_per_m))
        if require_reported_cost is None:
            self.require_reported_cost = api_format == 'responses'
        else:
            self.require_reported_cost = bool(require_reported_cost)
        self.provider_name = (provider_name.strip() if provider_name and provider_name.strip()
                              else DEFAULT_PROVIDER_NAME if self.base == DEFAULT_BASE
                              else 'configured LLM provider')

    @classmethod
    def from_env(cls, env=None):
        source = os.environ if env is None else env
        key = source.get('WOLFIE_LLM_API_KEY') or source.get('EXPLABS_API_KEY', '')
        base = source.get('WOLFIE_LLM_BASE_URL') or DEFAULT_BASE
        model = source.get('WOLFIE_LLM_MODEL') or MODEL
        api_format = (source.get('WOLFIE_LLM_API_FORMAT') or 'responses').strip().casefold()
        raw_in = source.get('WOLFIE_LLM_INPUT_PRICE_USD', '').strip()
        raw_out = source.get('WOLFIE_LLM_OUTPUT_PRICE_USD', '').strip()
        in_price = _parse_non_negative_float('WOLFIE_LLM_INPUT_PRICE_USD', raw_in) if raw_in else None
        out_price = _parse_non_negative_float('WOLFIE_LLM_OUTPUT_PRICE_USD', raw_out) if raw_out else None
        raw_req = source.get('WOLFIE_LLM_REQUIRE_REPORTED_COST', '').strip()
        require_cost = _parse_bool('WOLFIE_LLM_REQUIRE_REPORTED_COST', raw_req) if raw_req else None
        provider_name = source.get('WOLFIE_LLM_PROVIDER_NAME') or None
        return cls(key, base=base, model=model, api_format=api_format,
                   input_price_per_m=in_price, output_price_per_m=out_price,
                   require_reported_cost=require_cost, provider_name=provider_name)

    def public_config(self):
        parsed = urlsplit(self.base)
        return {'provider': self.provider_name, 'base_host': parsed.hostname,
                'model': self.model, 'api_format': self.api_format,
                'key_present': bool(self.key),
                'require_reported_cost': self.require_reported_cost}

    def payload(self, model: str, instructions: str, messages: list, max_output: int):
        if model not in self.prices or not 1 <= max_output <= 4096:
            raise ValueError('Unpriced model or invalid output bound')
        if self.api_format == 'chat_completions':
            chat_messages = ([{'role': 'system', 'content': instructions}] if instructions else []) + list(messages)
            result: dict = {'model': model, 'messages': chat_messages, 'max_tokens': max_output}
        else:
            result = {'model': model, 'instructions': instructions, 'input': messages,
                      'max_output_tokens': max_output, 'store': False}
        limit = 28000 if max_output <= 2000 else 60000
        if len(json.dumps(result, ensure_ascii=False).encode()) > limit:
            raise ValueError('Model input exceeds the request limit')
        return result

    def cost(self, model: str, input_tokens: int, output_tokens: int):
        inp, out = self.prices[model]
        return math.ceil((input_tokens * inp + output_tokens * out) * 1.25)

    def estimate_cost(self, model: str, input_tokens: int, output_tokens: int):
        inp, out = self.prices[model]
        # USD per 1M tokens * tokens == integer micro-USD when rounded up.
        return math.ceil(input_tokens * inp + output_tokens * out)

    def reserve_cost(self, payload: dict):
        # UTF-8 bytes upper-bound text token count; extra allowance covers protocol framing.
        bound = len(json.dumps(payload, ensure_ascii=False).encode()) + 4096
        max_out = payload.get('max_output_tokens', payload.get('max_tokens'))
        if type(max_out) is not int:
            raise ValueError('Missing output token bound')
        return self.cost(payload['model'], bound, max_out)

    def _cost_micro(self, usage: dict, model: str, inp: int, out: int):
        if 'cost' not in usage:
            if self.require_reported_cost:
                raise ValueError('Missing reported cost')
            return self.estimate_cost(model, inp, out), True
        raw_cost = usage['cost']
        if isinstance(raw_cost, bool):
            raise TypeError('Invalid cost')
        cost = Decimal(str(raw_cost))
        if not cost.is_finite() or cost < 0:
            raise ValueError('Invalid cost')
        if usage.get('is_byok'):
            upstream = Decimal(str(usage['cost_details']['upstream_inference_cost']))
            if not upstream.is_finite() or upstream < 0:
                raise ValueError('Invalid upstream cost')
            cost += upstream
        return int((cost * 1_000_000).to_integral_value(rounding=ROUND_CEILING)), False

    def complete(self, payload: dict):
        if not self.key:
            raise ServiceError('Model credentials unavailable')
        path = '/chat/completions' if self.api_format == 'chat_completions' else '/responses'
        result = post_json(self.base + path, payload,
                           {'Authorization': 'Bearer ' + self.key})
        try:
            usage = result['usage']
            if self.api_format == 'chat_completions':
                inp, out = usage['prompt_tokens'], usage['completion_tokens']
            else:
                inp, out = usage['input_tokens'], usage['output_tokens']
            if type(inp) is not int or type(out) is not int or min(inp, out) < 0:
                raise ValueError('Invalid usage')
            cost_micro, estimated = self._cost_micro(usage, payload['model'], inp, out)
            if self.api_format == 'chat_completions':
                choices = result.get('choices') or []
                first = choices[0] if choices and isinstance(choices[0], dict) else {}
                raw_msg = first.get('message')
                message = raw_msg if isinstance(raw_msg, dict) else {}
                raw_content = message.get('content', '')
                if isinstance(raw_content, str):
                    text = raw_content.strip()
                elif isinstance(raw_content, list):
                    text = '\n'.join(part['text'] for part in raw_content
                                     if isinstance(part, dict) and part.get('type') == 'text'
                                     and isinstance(part.get('text'), str)).strip()
                else:
                    text = ''
                incomplete = first.get('finish_reason') == 'length'
            else:
                text = '\n'.join(part['text'] for item in result.get('output', [])
                                 if item.get('type') == 'message' for part in item.get('content', [])
                                 if part.get('type') == 'output_text')
                incomplete = result.get('status') == 'incomplete'
            if not text:
                text = 'I could not finish that answer. Please try a smaller, more specific question.'
            if incomplete:
                ticks = open_fence(text)
                if ticks:  # Keep the notice below out of a cut-off code block.
                    text += '\n' + ticks
                text += '\n\nThis answer reached its length limit. Ask me to focus on one part.'
            return {'text': text, 'cost_micro': cost_micro, 'cost_estimated': estimated,
                    'input_tokens': inp, 'output_tokens': out, 'response_id': result.get('id'),
                    'model': payload['model']}
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise ServiceError('Model returned no trustworthy usage record; reservation retained') from None


class Telegram:
    def __init__(self, token: str, base='https://api.telegram.org'):
        self.base = base + '/bot' + token

    def call(self, method: str, payload=None, timeout=45):
        # "typing…" is disposable: short timeout and never worth waiting for.
        typing = method == 'sendChatAction'
        retries = 0 if typing else 2
        while True:
            try:
                result = post_json(self.base + '/' + method, payload or {},
                                   timeout=5 if typing else timeout)
                break
            except ServiceError as exc:
                # Only a 429 with a short wait is a definite "not done". Timeouts and
                # 5xx have unknown outcomes, so retrying them could send twice.
                if not retries or exc.retry_after is None or exc.retry_after > 30:
                    raise
                retries -= 1
                time.sleep(exc.retry_after)
        if result.get('ok') is not True:
            raise ServiceError('Telegram rejected the request')
        return result.get('result')

    def member(self, chat: int, user: int):
        return self.call('getChatMember', {'chat_id': chat, 'user_id': user})

    def send(self, chat: int, text: str, topic=None, reply_to=None, buttons=None, spans=()):
        chunks = split(text, spans)
        results = []
        for index, (chunk, entities) in enumerate(chunks):
            payload = {'chat_id': chat, 'text': chunk,
                       'link_preview_options': {'is_disabled': True}}
            if entities:
                payload['entities'] = entities
            if topic is not None:
                payload['message_thread_id'] = topic
            if reply_to is not None:
                payload['reply_parameters'] = {'message_id': reply_to, 'allow_sending_without_reply': True}
            if buttons and index == len(chunks) - 1:
                payload['reply_markup'] = {'inline_keyboard': buttons}
            try:
                results.append(self.call('sendMessage', payload))
            except ServiceError as exc:
                # A 400 means nothing was sent, so the same text can go without formatting.
                if exc.status != 400 or not entities:
                    raise
                del payload['entities']
                results.append(self.call('sendMessage', payload))
        return results
