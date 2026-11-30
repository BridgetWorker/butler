"""compose.py additions: mentions_model (self-referential phrasing only) and clean_block."""
import pytest

from butler.compose import clean_block, mentions_model


@pytest.mark.parametrize('text', [
    'As an AI, I cannot help', 'I am an AI', "I'm an AI and", 'I’m an AI', 'Your AI assistant is ready',
    'as a language model I', 'This language model said', 'As a model, I', 'a Large Language Model wrote this', 'AS AN AI',
])
def test_self_referential_phrasing_is_flagged(text):
    assert mentions_model(text)


@pytest.mark.parametrize('text', [
    'Google AI Pro renewal: your plan renews Dec 3', 'Anthropic: your Claude subscription receipt',
    'OpenAI API usage report', 'GPT-5 release notes', 'Claude Code update', 'AI Pro trial ends Friday',
    'Pay the Anthropic invoice', 'Reminder: renew Google AI Pro', 'Email from Claude Support', '', None,
    'Say hi to Ai Ling', 'her model number is 4', 'train a model at work',
])
def test_plain_mentions_of_ai_products_are_not_flagged(text):
    assert not mentions_model(text)


def test_clean_block_keeps_newlines_and_strips_style_violations():
    raw = 'Hi Jane\U0001F600,\r\n\r\n\r\nThanks -- really — truly.\n   Best  regards  '
    assert clean_block(raw, 200) == 'Hi Jane,\n\nThanks - really - truly.\nBest regards'


def test_clean_block_limit():
    out = clean_block('word ' * 100 + '\nnext line', 50)
    assert len(out) <= 50 and out.endswith('...')
    assert clean_block('', 10) == '' and clean_block(None, 10) == ''
