"""One page to a storable outcome (spec 4.1, 4.2).

resolve(settings, page, first=None): `first` is a reply the nightly batch
already paid for; without it the ladder starts with a real-time request.

  1. send the page: as a PDF, or as an image when the single-page PDF is over
     MAX_PAGE_PDF_BYTES
  2. refusal, empty output, or an unknown finish: one more try
  3. finish=length: one retry at LENGTH_RETRY_MAX_TOKENS (if parse_length_retry);
     never an identical retry
  4. still unsettled: the page's own text layer (status 'fallback')
  A finished page with an HTML table gets one retry; the better reply is kept.

Only page-content problems reach step 4. FatalParseError and
TransientParseError propagate (with the page number and the spend so far): an
outage or an empty credit balance must never be stored as fallback text.
"""
import logging
from dataclasses import dataclass, field

from worker.parsing import openrouter, policy, quality, render
from worker.parsing.openrouter import Attempt, FatalParseError, TransientParseError
from worker.parsing.pages import SourcePage

logger = logging.getLogger(__name__)


@dataclass
class PageOutcome:
    status: str                 # done | fallback
    method: str                 # pdf | image | text_layer
    text: str
    finish: str | None
    attempts: int
    cost: float
    error: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    quality: float | None = None
    flags: list = field(default_factory=list)


class _Run:
    def __init__(self, settings, page: SourcePage):
        self.s, self.page = settings, page
        self.attempts, self.cost, self.last_finish = 0, 0.0, None
        self.tokens = [None, None, None]

    def count(self, a: Attempt) -> Attempt:
        self.attempts += 1
        self.cost += a.cost
        self.last_finish = a.finish
        for i, v in enumerate((a.input_tokens, a.output_tokens, a.reasoning_tokens)):
            if v is not None:
                self.tokens[i] = (self.tokens[i] or 0) + v
        return a

    def send(self, kind: str, max_tokens: int = policy.MAX_TOKENS,
             timeout: float | None = None) -> Attempt:
        route = self.s.parse_openrouter_model
        if kind == "pdf":
            body = policy.openrouter_body(route, self.page.pdf, max_tokens=max_tokens)
        else:
            body = policy.openrouter_image_body(route, render.render(self.page.pdf),
                                                max_tokens=max_tokens)
        try:
            return self.count(openrouter.request(self.s, body, timeout))
        except (FatalParseError, TransientParseError) as exc:
            wrapped = type(exc)(f"page {self.page.number}: {exc}")
            wrapped.cost = self.cost + getattr(exc, "cost", 0.0)
            raise wrapped from exc

    def problem(self, a: Attempt) -> str | None:
        return policy.page_problem(policy.normalize(a.text), a.finish, self.page.layer_chars)

    def _out(self, status, method, text, error, q, flags) -> PageOutcome:
        return PageOutcome(status=status, method=method, text=text, finish=self.last_finish,
                           attempts=self.attempts, cost=self.cost, error=error,
                           input_tokens=self.tokens[0], output_tokens=self.tokens[1],
                           reasoning_tokens=self.tokens[2], quality=q, flags=flags)

    def done(self, text: str, method: str) -> PageOutcome:
        q = quality.score(text, render.text_layer(self.page.pdf))
        flags = ["low_quality"] if q is not None and q < self.s.parse_quality_flag_below else []
        return self._out("done", method, text, None, q, flags)

    def fallback(self, reason: str) -> PageOutcome:
        logger.warning("page %d: using its text layer (%s)", self.page.number, reason)
        return self._out("fallback", "text_layer", render.text_layer(self.page.pdf).strip(),
                         reason, None, ["fallback"])


def resolve(settings, page: SourcePage, first: Attempt | None = None) -> PageOutcome:
    run = _Run(settings, page)
    kind = "image" if len(page.pdf) > policy.MAX_PAGE_PDF_BYTES else "pdf"
    try:
        a = run.count(first) if first is not None else run.send(kind)
        if a.finish != "length" and run.problem(a):
            a = run.send(kind)
        if a.finish == "length" and settings.parse_length_retry:
            a = run.send(kind, max_tokens=policy.LENGTH_RETRY_MAX_TOKENS,
                         timeout=policy.LENGTH_RETRY_TIMEOUT_S)
        problem = run.problem(a)
        if problem:
            return run.fallback(problem)
        text = policy.normalize(a.text)
        if policy.has_html_table(text):
            b = run.send(kind)
            if not run.problem(b) and not policy.has_html_table(policy.normalize(b.text)):
                text = policy.normalize(b.text)
            else:
                run.last_finish = a.finish   # a is the reply kept, so it owns the finish
                logger.warning("page %d: HTML table kept after one retry", page.number)
        return run.done(text, kind)
    except render.RenderError as exc:
        return run.fallback(str(exc))
