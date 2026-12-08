# vc
from rich.logging import RichHandler
from rich.text import Text


class ITDRichHandler(RichHandler):
    def render_message(self, record, message):
        if not getattr(record, 'markup', self.markup):
            return super().render_message(record, message)

        text = Text.from_markup(message)
        markup_spans, text.spans = text.spans, []
        highlighter = getattr(record, 'highlighter', self.highlighter)
        if highlighter:
            highlighter.highlight(text)
        text.spans.extend(markup_spans)
        if self.keywords:
            text.highlight_words(self.keywords, 'logging.keyword')
        return text
