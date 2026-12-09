class CommandHandler:
    def __init__(self, command, callback):
        self.command = command
        self.callback = callback


class ContextTypes:
    DEFAULT_TYPE = object


class _JobQueue:
    def __init__(self):
        self.jobs = []

    def run_repeating(self, callback, interval, first=0, name=None,
                      job_kwargs=None):
        self.jobs.append(
            {"callback": callback, "interval": interval,
             "first": first, "name": name, "job_kwargs": job_kwargs}
        )


class Application:
    last = None

    def __init__(self, token):
        self.token = token
        self.handlers = []
        self.error_handlers = []
        self.job_queue = _JobQueue()
        self.polling = False
        Application.last = self

    @staticmethod
    def builder():
        return _Builder()

    def add_handler(self, handler):
        self.handlers.append(handler)

    def add_error_handler(self, handler):
        self.error_handlers.append(handler)

    def run_polling(self):
        self.polling = True
        print("STUB run_polling called")


class _Builder:
    def __init__(self):
        self._token = None

    def token(self, token):
        self._token = token
        return self

    def build(self):
        return Application(self._token)
