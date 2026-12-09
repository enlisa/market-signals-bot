"""Minimal stand-in for python-telegram-bot, used ONLY by the tests when
the real library is not installed. It is never imported in production."""


class Update:
    pass
