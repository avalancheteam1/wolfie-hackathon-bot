"""Bounded HTTP clients. Error strings never contain URLs, credentials or bodies."""

import json
import math
import urllib.error
import urllib.request
from decimal import ROUND_CEILING, Decimal, InvalidOperation

# Experiential catalog list prices, USD per million tokens. V4 Flash's free
# promotion still stamps usage.cost, so reserve its paid list price as the
# fallback and settle the reported actual cost (normally zero) after each call.
MODEL = 'deepseek-v4-flash'
PRICES = {MODEL: (0.042, 0.085)}


class ServiceError(Exception):
    def __init__(self, message, *, code=None):
        super().__init__(message)
        self.code = code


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
        reason = None
        try:
            # Classify known failures without exposing provider bodies or credentials.
            raw = exc.read(8193)
            if code in (402, 429) and len(raw) <= 8192:
                error = json.loads(raw).get('error')
                if isinstance(error, dict) and error.get('code') == 'insufficient_quota':
                    reason = 'insufficient_quota'
        except (OSError, ValueError, AttributeError):
            pass
        finally:
            exc.close()
        raise ServiceError(f'Service HTTP {code}', code=reason) from None
    except (OSError, ValueError):
        raise ServiceError('Service request failed or returned invalid JSON') from None


class ModelClient:
    def __init__(self, key: str, base='https://api.experientiallabs.ai/v1'):
        self.key = key
        self.base = base

    def payload(self, model: str, instructions: str, messages: list, max_output: int):
        if model not in PRICES or not 1 <= max_output <= 4096:
            raise ValueError('Unpriced model or invalid output bound')
        result = {'model': model, 'instructions': instructions, 'input': messages,
                  'max_output_tokens': max_output, 'store': False}
        limit = 28000 if max_output <= 2000 else 60000
        if len(json.dumps(result, ensure_ascii=False).encode()) > limit:
            raise ValueError('Model input exceeds the request limit')
        return result

    @staticmethod
    def cost(model: str, input_tokens: int, output_tokens: int):
        inp, out = PRICES[model]
        return math.ceil((input_tokens * inp + output_tokens * out) * 1.25)

    def reserve_cost(self, payload: dict):
        # UTF-8 bytes upper-bound text token count; extra allowance covers protocol framing.
        bound = len(json.dumps(payload, ensure_ascii=False).encode()) + 4096
        return self.cost(payload['model'], bound, payload['max_output_tokens'])

    def complete(self, payload: dict):
        if not self.key:
            raise ServiceError('Model credentials unavailable')
        result = post_json(self.base + '/responses', payload,
                           {'Authorization': 'Bearer ' + self.key})
        try:
            usage = result['usage']
            inp, out = usage['input_tokens'], usage['output_tokens']
            if type(inp) is not int or type(out) is not int or min(inp, out) < 0:
                raise ValueError('Invalid usage')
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
            cost_micro = int((cost * 1_000_000).to_integral_value(rounding=ROUND_CEILING))
            text = '\n'.join(part['text'] for item in result.get('output', [])
                             if item.get('type') == 'message' for part in item.get('content', [])
                             if part.get('type') == 'output_text')
            if not text:
                text = 'I could not finish that answer. Please try a smaller, more specific question.'
            if result.get('status') == 'incomplete':
                text += '\n\nThis answer reached its length limit. Ask me to focus on one part.'
            return {'text': text, 'cost_micro': cost_micro,
                    'input_tokens': inp, 'output_tokens': out, 'response_id': result.get('id'),
                    'model': payload['model']}
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise ServiceError('Model returned no trustworthy usage record; reservation retained') from None


class Telegram:
    def __init__(self, token: str, base='https://api.telegram.org'):
        self.base = base + '/bot' + token

    def call(self, method: str, payload=None, timeout=45):
        result = post_json(self.base + '/' + method, payload or {}, timeout=timeout)
        if result.get('ok') is not True:
            raise ServiceError('Telegram rejected the request')
        return result.get('result')

    def member(self, chat: int, user: int):
        return self.call('getChatMember', {'chat_id': chat, 'user_id': user})

    def send(self, chat: int, text: str, topic=None, reply_to=None, buttons=None):
        # 1,800 Unicode characters stay below Telegram's UTF-16 limit even with emoji.
        chunks = [text[i:i + 1800] for i in range(0, len(text), 1800)] or ['…']
        results = []
        for index, chunk in enumerate(chunks[:12]):
            payload = {'chat_id': chat, 'text': chunk,
                       'link_preview_options': {'is_disabled': True}}
            if topic is not None:
                payload['message_thread_id'] = topic
            if reply_to is not None:
                payload['reply_parameters'] = {'message_id': reply_to, 'allow_sending_without_reply': True}
            if buttons and index == len(chunks[:12]) - 1:
                payload['reply_markup'] = {'inline_keyboard': buttons}
            results.append(self.call('sendMessage', payload))
        return results
