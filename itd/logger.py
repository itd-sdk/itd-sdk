from copy import copy
from logging import Formatter, Logger, StreamHandler, getLogger
from re import compile
from sys import stdout

_TAG = compile(r'(\\*)\[([a-z#/@][^[]*?)]')


# vc
def strip_markup(text: str) -> str:
    def repl(match) -> str:
        slashes, tag = match.groups()
        if len(slashes) % 2:
            return '\\' * (len(slashes) // 2) + f'[{tag}]'
        return '\\' * (len(slashes) // 2)

    return _TAG.sub(repl, text)


# vc
def _escape_arg(value):
    if isinstance(value, (int, float)):
        return value
    from rich.markup import escape

    return escape(str(value))


class ITDFormatter(Formatter):
    def __init__(self, fmt: str | None = None, colorful: bool = True) -> None:
        super().__init__(fmt, '%m.%d %H:%M:%S')
        self.colorful = colorful

    # vc
    def format(self, record):
        record = copy(record)
        if self.colorful:
            record.display_name = f'[bold]{record.name}:[/bold] '
            if isinstance(record.args, tuple):
                record.args = tuple(_escape_arg(arg) for arg in record.args)
        else:
            record.display_name = f'{record.name}: '
            record.msg = strip_markup(str(record.msg))
        return super().format(record)


def get_logger(name: str) -> Logger:
    return getLogger(f'itd.{name}')


def set_logging_config(*, enabled: bool = False, level: str = 'info', colorful: bool = True):
    level = level.upper()
    base_logger = getLogger('itd')
    base_logger.propagate = False

    # always remove current handlers
    # if enabled=True, it will added again (and without conflicts/old)
    # else, it will be already removed
    for h in list(base_logger.handlers):
        base_logger.removeHandler(h)

    if enabled:
        ITDRichHandler = None
        if colorful is not False:
            try:
                from itd._logger_rich import ITDRichHandler
            except ImportError:
                pass

        if ITDRichHandler is not None:
            handler = ITDRichHandler(rich_tracebacks=True, markup=True, enable_link_path=False)
            formatter = ITDFormatter('%(display_name)s%(message)s')
        else:
            handler = StreamHandler(stream=stdout)
            formatter = ITDFormatter('%(asctime)s [%(levelname)s] %(display_name)s%(message)s', False)

        handler.setFormatter(formatter)

        base_logger.setLevel(level)
        base_logger.addHandler(handler)
