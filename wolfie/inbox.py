"""Project Telegram updates onto the fields needed for safe replay."""

import re

from .secret_filter import contains_secret

QUOTE_CHARS = 1500


def fields(source, *names):
    return {name: source[name] for name in names if name in source}


def wolfie_text(message: dict, topic, username: str):
    """Ordinary forum messages also reply to the message that created their topic."""
    quoted = message.get('reply_to_message') or {}
    author = quoted.get('from') or {}
    if not author.get('is_bot') or not author.get('username'):
        return None
    if username and str(author['username']).casefold() != username.casefold():
        return None
    if 'forum_topic_created' in quoted or (topic is not None and quoted.get('message_id') == topic):
        return None
    return quoted.get('text')


def mentioned(text: str, username: str):
    return re.search(rf'(?<![A-Za-z0-9_])@{re.escape(username)}(?![A-Za-z0-9_])', text, re.IGNORECASE)


def prepare(update: dict, username: str = '', allowed_chats: set | None = None) -> dict:
    result = {'update_id': update['update_id']}
    callback = update.get('callback_query') or {}
    original = (callback or update).get('message') or {}
    sender = (callback or original).get('from') or {}
    chat = original.get('chat') or {}
    if (sender.get('is_bot') or original.get('sender_chat') or
            (allowed_chats is not None and chat.get('type') != 'private'
             and chat.get('id') not in allowed_chats)):
        return result

    message = fields(original, 'message_id', 'message_thread_id')
    message['chat'] = fields(chat, 'id', 'type', 'is_forum')
    author = fields(sender, 'id')
    if callback:
        data = callback.get('data', '')
        if contains_secret(data) or contains_secret(callback['id']):
            return result
        # Only feedback buttons survive a keyboard refresh. Drop URLs and other metadata.
        keyboard = (original.get('reply_markup') or {}).get('inline_keyboard', [])
        votes = [[fields(button, 'text', 'callback_data') for button in row]
                 for row in keyboard if row and all(
                     re.fullmatch(r'fb:(up|down|failed):\d{1,20}', button.get('callback_data', ''))
                     and not contains_secret(button['text']) for button in row)]
        if votes:
            message['reply_markup'] = {'inline_keyboard': votes}
        result['callback_query'] = {'id': callback['id'], 'from': author, 'message': message, 'data': data}
        return result

    text = original.get('text', '').strip()
    command = text.partition(' ')[0]
    if (username and command.startswith('/') and '@' in command
            and command.partition('@')[2].casefold() != username.casefold()):
        return result
    quote = wolfie_text(original, message.get('message_thread_id'), username)
    if (username and chat.get('type') != 'private' and not command.startswith('/')
            and not mentioned(text, username) and quote is None):
        return result
    message['from'] = author
    if contains_secret(text):
        message['secret_warning'] = True
    else:
        if quote is not None:
            # Preserve reply routing even when the quote must not reach the model.
            name = original['reply_to_message']['from']['username']
            if not contains_secret(name):
                message['reply_to_message'] = {'from': {'is_bot': True, 'username': name},
                                               'text': '' if contains_secret(quote) else quote[:QUOTE_CHARS]}
        message['text'] = text
        for key in ('document', 'photo', 'voice'):
            if key in original:
                message[key] = True
    result['message'] = message
    return result
