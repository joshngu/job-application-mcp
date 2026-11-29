"""Browser-based application filling (Greenhouse / Lever / Ashby hosted forms).

Flow:
  open_form(job)        -> launches a visible browser, enumerates every form field,
                           auto-maps the standard ones from the profile.
  fill_form(job, ...)   -> fills standard fields + LLM-provided answers, uploads the
                           resume / cover letter, screenshots, and (only if asked)
                           clicks submit.

The browser stays open between calls so a human can review, fix anything the
filler missed (custom dropdowns, CAPTCHAs) and press submit themselves.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path
from typing import Any

from . import db

log = logging.getLogger(__name__)

_ENUMERATE_JS = r"""
() => {
  const txt = el => (el ? (el.innerText || el.textContent || '') : '').replace(/\s+/g, ' ').trim();
  const visible = el => {
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return (r.width > 0 || r.height > 0) && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const GENERIC = /^(attach|upload( a)?( file)?|choose( a)? file|browse|select( a)? file|or drag.*|drag and drop.*|dropbox|google drive|enter manually|select\.*|start typing\.*|type here\.*|no file chosen|accepted file types.*)$/i;
  const ownLabel = el => (el.labels && el.labels.length) ? txt(el.labels[0]) : '';
  // Label from surrounding markup: walk up to the nearest ancestor that holds all
  // members (one input, or a radio/checkbox group) and take its first line of
  // text after removing the members' own option text. Stop before swallowing
  // another field's container.
  const contextLabel = members => {
    const excl = members.flatMap(m => [ownLabel(m), ...(m.tagName === 'SELECT' ? [...m.options].map(o => o.text.trim()) : [])])
                        .filter(Boolean).sort((a, b) => b.length - a.length);
    let p = members[0].parentElement;
    for (let i = 0; i < 8 && p && p !== document.body; i++, p = p.parentElement) {
      if (!members.every(m => p.contains(m))) continue;
      let t = p.innerText || '';
      for (const x of excl) t = t.split(x).join('\n');
      const line = t.split('\n').map(s => s.trim()).find(s => s && !GENERIC.test(s));
      if (line) return line;
      const others = [...p.querySelectorAll('input, select, textarea')]
        .filter(x => !members.includes(x) && !skip.has(x.type));
      if (others.length) break;
    }
    return '';
  };
  const labelOf = el => {
    const own = ownLabel(el); if (own && !GENERIC.test(own)) return own;
    const al = el.getAttribute('aria-label'); if (al && !GENERIC.test(al.trim())) return al.trim();
    const lb = el.getAttribute('aria-labelledby');
    if (lb) { const t = lb.split(/\s+/).map(id => txt(document.getElementById(id))).join(' ').trim(); if (t && !GENERIC.test(t)) return t; }
    return contextLabel([el]) || el.placeholder || el.name || el.id || '';
  };
  // The element holding a group's question text: a <legend>, an aria-labelledby
  // target, or (Ashby) a direct-child <label> that isn't one of the options' labels.
  const groupLabelEl = (el, members) => {
    const fs = el.closest('fieldset, [role=radiogroup], [role=group]');
    if (!fs) return null;
    const by = fs.getAttribute('aria-labelledby');
    return fs.querySelector(':scope > legend') || (by && document.getElementById(by)) ||
           [...fs.querySelectorAll(':scope > label')].find(l => !members.some(m => m.labels && [...m.labels].includes(l))) ||
           fs.querySelector('legend');
  };
  const groupLabel = (el, members) => {
    const lg = groupLabelEl(el, members);
    if (lg && txt(lg)) return txt(lg);
    const fs = el.closest('fieldset, [role=radiogroup], [role=group]');
    if (fs && fs.getAttribute('aria-label')) return fs.getAttribute('aria-label');
    return contextLabel(members) || el.name;
  };
  // Required markers often live only in CSS (Ashby: label::after { content: "*" }).
  const STAR = /[*✱]/;
  const labelReq = l => !!l && (STAR.test(getComputedStyle(l, '::after').content || '') ||
                                STAR.test(getComputedStyle(l, '::before').content || '') ||
                                (/(^|[\s_-])required/i.test(typeof l.className === 'string' ? l.className : '') &&
                                 !/(not|non|un)[-_]?required/i.test(l.className)));
  const isReq = (el, label, labelEl) => el.required || el.getAttribute('aria-required') === 'true' ||
    /[*✱]\s*$/.test(label) || labelReq(labelEl || (el.labels && el.labels[0]));
  // Yes/No toggle buttons backed by a hidden checkbox (Ashby boolean questions).
  const buttonGroup = el => {
    if (el.type !== 'checkbox' || !el.parentElement) return null;
    const btns = [...el.parentElement.querySelectorAll(':scope > button[aria-pressed]')];
    return btns.length >= 2 ? btns : null;
  };
  const labelFor = key => key ? document.querySelector('label[for="' + CSS.escape(key) + '"]') : null;

  // Passwords are never read or filled: the user types those themselves.
  const skip = new Set(['hidden', 'submit', 'button', 'image', 'reset', 'search', 'password']);
  const els = [...document.querySelectorAll('input, textarea, select')].filter(el => !skip.has(el.type));
  const fields = [], groups = {};
  els.forEach((el, i) => {
    el.setAttribute('data-jobmcp', String(i));
    // shadow inputs behind custom widgets (e.g. react-select's requiredInput)
    if (el.tabIndex === -1 && el.getAttribute('aria-hidden') === 'true') return;
    if (el.type !== 'file' && !visible(el) && el.type !== 'radio' && el.type !== 'checkbox') return;
    const btns = buttonGroup(el);
    if (btns) {
      const container = el.closest('[data-field-path]') || el.parentElement.parentElement;
      const lab = labelFor(el.name) || labelFor(el.id) || (container && container.querySelector('label'));
      const label = (lab && txt(lab)) || contextLabel([el, ...btns]) || el.name;
      const options = btns.map((b, j) => {
        const idx = i + '-opt-' + j;
        b.setAttribute('data-jobmcp', idx);
        return { idx, label: txt(b) };
      });
      fields.push({ key: 'buttons:' + (el.name || i), label, kind: 'button_group',
                    required: isReq(el, label, lab), options });
      return;
    }
    // Checkboxes with distinct names inside one fieldset are still one question.
    const fs = el.type === 'checkbox' ? el.closest('fieldset') : null;
    const fsMembers = fs ? [...fs.querySelectorAll('input[type=checkbox]')] : [];
    const sameName = el.type === 'checkbox' && el.name &&
      document.querySelectorAll('input[type=checkbox][name="' + CSS.escape(el.name) + '"]').length > 1;
    if (el.type === 'radio' || sameName || fsMembers.length > 1) {
      let key, members;
      if (el.type === 'radio' || sameName) {
        key = el.type + ':' + el.name;
        members = [...document.querySelectorAll('input[type=' + el.type + '][name="' + CSS.escape(el.name) + '"]')];
      } else {
        if (!fs.hasAttribute('data-jobmcp-fs')) fs.setAttribute('data-jobmcp-fs', String(i));
        key = 'checkbox:fieldset-' + fs.getAttribute('data-jobmcp-fs');
        members = fsMembers;
      }
      if (!groups[key]) {
        const label = groupLabel(el, members);
        groups[key] = { key, label, kind: el.type === 'radio' ? 'radio' : 'checkbox_group',
                        required: isReq(el, label, groupLabelEl(el, members)), options: [] };
        fields.push(groups[key]);
      }
      groups[key].options.push({ idx: String(i), label: labelOf(el) || el.value });
      return;
    }
    const label = labelOf(el);
    const f = { key: String(i), label, required: isReq(el, label), value: el.value || '' };
    if (el.tagName === 'SELECT') {
      f.kind = 'select';
      f.options = [...el.options].map(o => o.text.trim()).filter(t => t && !/^select/i.test(t));
    } else if (el.tagName === 'TEXTAREA') f.kind = 'textarea';
    else if (el.getAttribute('role') === 'combobox') f.kind = 'combobox';
    else if (el.type === 'checkbox') f.kind = 'checkbox';
    else if (el.type === 'file') f.kind = 'file';
    else f.kind = 'text';
    fields.push(f);
  });
  return fields;
}
"""

# label regex -> profile key. First match wins; order matters.
STANDARD_FIELDS: list[tuple[re.Pattern, str]] = [(re.compile(p, re.I), k) for p, k in [
    (r"first name|given name|preferred first", "first_name"),
    (r"last name|surname|family name", "last_name"),
    (r"^\s*(full |legal |your )?name\s*[*✱]?\s*$|^what is your (full |legal )?name", "name"),
    (r"e-?mail", "email"),
    (r"phone|mobile", "phone"),
    (r"linkedin", "linkedin"),
    (r"github", "github"),
    (r"website|portfolio|personal (site|url)", "website"),
    (r"current (company|employer)|^\s*(company|organi[sz]ation)\s*\*?$", "current_company"),
    (r"^\s*(current )?location|city|where are you (located|based)", "location"),
]]
RESUME_RE = re.compile(r"resume|résumé|\bcv\b", re.I)
COVER_RE = re.compile(r"cover letter", re.I)
AUTOFILL_RE = re.compile(r"autofill|auto-fill|parse (your )?resume", re.I)
SUCCESS_RE = re.compile(r"thank you|thanks for applying|application (has been )?(received|submitted)|we.ve received", re.I)


class Session:
    def __init__(self, page: Any, job: dict[str, Any], fields: list[dict[str, Any]]):
        self.page, self.job, self.fields = page, job, fields
        self.uploaded: dict[str, str] = {}  # field key -> file attached in this session


_pw = None
_context = None
_sessions: dict[str, Session] = {}
_lock = asyncio.Lock()


async def _get_context():
    global _pw, _context
    if _context is None:
        try:
            from playwright.async_api import async_playwright
        except ImportError as e:  # pragma: no cover
            raise RuntimeError("playwright not installed: pip install playwright && playwright install chromium") from e
        _pw = await async_playwright().start()
        try:
            _context = await _pw.chromium.launch_persistent_context(
                str(db.data_dir() / "browser-profile"),
                headless=os.environ.get("JOB_MCP_HEADLESS", "").lower() in ("1", "true", "yes"),
                viewport={"width": 1280, "height": 900})
        except Exception as e:
            await _pw.stop()
            _pw = None
            raise RuntimeError(f"Could not launch Chromium ({e}). Run: playwright install chromium") from e
    return _context


async def _wait_for(page: Any, selector: str, timeout_ms: int) -> bool:
    try:
        await page.wait_for_selector(selector, state="attached", timeout=timeout_ms)
        return True
    except Exception:  # noqa: BLE001 - timeout
        return False


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", s.lower().replace("*", "")).strip()


def _standard_value(field: dict[str, Any], profile: dict[str, Any]) -> tuple[str | None, Any]:
    label = field["label"] or ""
    if field["kind"] == "file":
        if AUTOFILL_RE.search(label):
            return "skip_autofill_upload", None  # ATS resume-parsers overwrite our values
        if COVER_RE.search(label):
            return "cover_letter_file", None
        if RESUME_RE.search(label) or not label:
            return "resume_path", profile.get("resume_path")
        return None, None
    if field["kind"] == "textarea" and COVER_RE.search(label):
        return "cover_letter_text", None
    if field["kind"] not in ("text", "combobox", "textarea"):
        return None, None
    for rx, key in STANDARD_FIELDS:
        if rx.search(label):
            return key, profile.get(key)
    return None, None


def _match_answer(field: dict[str, Any], answers: dict[str, Any]) -> Any:
    if field["key"] in answers:
        return answers[field["key"]]
    fl = _norm(field["label"] or "")
    if not fl:
        return None
    norm_answers = {_norm(k): v for k, v in answers.items()}
    if fl in norm_answers:
        return norm_answers[fl]
    # Tolerate truncated labels: the answer key may be a prefix/substring of the
    # field label, never the reverse (a short label like "Country" must not
    # grab the answer for "Please select the country where you reside").
    best = max((k for k in norm_answers if k and k in fl), key=len, default=None)
    return norm_answers[best] if best is not None else None


ALIASES = {
    "united states": ["us", "usa", "united states of america", "u.s.", "united states"],
    "united kingdom": ["uk", "united kingdom", "great britain", "gb"],
    "united arab emirates": ["uae", "united arab emirates"],
}


US_STATES = dict(zip(
    "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH "
    "NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY".split(),
    ["Alabama", "Alaska", "Arizona", "Arkansas", "California", "Colorado", "Connecticut",
     "Delaware", "District of Columbia", "Florida", "Georgia", "Hawaii", "Idaho", "Illinois",
     "Indiana", "Iowa", "Kansas", "Kentucky", "Louisiana", "Maine", "Maryland", "Massachusetts",
     "Michigan", "Minnesota", "Mississippi", "Missouri", "Montana", "Nebraska", "Nevada",
     "New Hampshire", "New Jersey", "New Mexico", "New York", "North Carolina", "North Dakota",
     "Ohio", "Oklahoma", "Oregon", "Pennsylvania", "Rhode Island", "South Carolina",
     "South Dakota", "Tennessee", "Texas", "Utah", "Vermont", "Virginia", "Washington",
     "West Virginia", "Wisconsin", "Wyoming"]))
CITY_STATE_RE = re.compile(r"^\s*([^,]+),\s*([A-Za-z]{2})\s*$")


def _variants(value: str) -> list[str]:
    v = _norm(value)
    for group in ALIASES.values():
        normed = [_norm(g) for g in group]
        if v in normed:
            return [v] + [g for g in normed if g != v]
    m = CITY_STATE_RE.match(value)
    if m and m.group(2).upper() in US_STATES:  # "Houston, TX" also matches "Houston, Texas, ..."
        return [v, _norm(f"{m.group(1)} {US_STATES[m.group(2).upper()]}")]
    return [v]


def _as_choice(value: Any) -> Any:
    """Booleans answer Yes/No questions."""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    return value


def _option_matches(options: list[str], value: str) -> list[str]:
    """Options that fit `value`: an exact (or alias) match alone if there is one,
    otherwise every option containing it (or contained in it)."""
    vs = [v for v in _variants(str(value)) if v]
    for v in vs:
        for o in options:
            if _norm(o) == v:
                return [o]
    for v in vs:
        hits = [o for o in options if (no := _norm(o)) and (v in no or (len(no) > 3 and no in v))]
        if hits:
            hits = list(dict.fromkeys(hits))
            # "Houston, Texas, United States" over "South Houston, Texas, ...": an option
            # that starts with the value beats ones that merely contain it.
            starts = [o for o in hits if _norm(o).startswith(v)]
            return starts if len(starts) == 1 else hits
    return []


def _pick_option(options: list[str], value: str) -> str | None:
    """The single option that fits `value`, or None when none or several do:
    "University of Houston" must not silently become "...- Clear Lake" when
    "...- Main Campus" is also listed."""
    hits = _option_matches(options, value)
    return hits[0] if len(hits) == 1 else None


async def _visible_options(page: Any, wait_ms: int) -> tuple[Any, list[str]]:
    opts = page.locator("[role=option]:visible")
    waited = 0
    while True:
        texts = [t.strip() for t in await opts.all_inner_texts()]
        texts = [t for t in texts if t and not re.match(r"no (options|results)", t, re.I)]
        if texts or waited >= wait_ms:
            return opts, texts
        await page.wait_for_timeout(250)
        waited += 250


async def _fill_field(page: Any, f: dict[str, Any], value: Any) -> str | None:
    """Fill one field. Returns the value actually set (option text for choice
    fields, so fuzzy picks are visible to the caller), or None on failure."""
    kind = f["kind"]
    if kind in ("radio", "checkbox_group", "button_group", "select", "combobox"):
        value = [_as_choice(v) for v in value] if isinstance(value, list) else _as_choice(value)
    try:
        if kind == "button_group":
            opt = _pick_option([o["label"] for o in f["options"]], str(value))
            if not opt:
                return None
            idx = next(o["idx"] for o in f["options"] if o["label"] == opt)
            btn = page.locator(f'[data-jobmcp="{idx}"]')
            if await btn.get_attribute("aria-pressed") != "true":
                await btn.click(timeout=3000)
            return opt if await btn.get_attribute("aria-pressed") == "true" else None
        if kind in ("radio", "checkbox_group"):
            wanted = value if isinstance(value, list) else [value]
            picked = []
            for w in wanted:
                opt = _pick_option([o["label"] for o in f["options"]], str(w))
                if not opt:
                    continue
                idx = next(o["idx"] for o in f["options"] if o["label"] == opt)
                opt_loc = page.locator(f'[data-jobmcp="{idx}"]')
                try:
                    await opt_loc.check(force=True, timeout=3000)
                except Exception:  # noqa: BLE001 - styled inputs: click via DOM
                    await opt_loc.evaluate("e => e.click()")
                if await opt_loc.is_checked():
                    picked.append(opt)
            return ", ".join(picked) or None
        loc = page.locator(f'[data-jobmcp="{f["key"]}"]')
        if kind == "file":
            await loc.set_input_files(str(value), timeout=5000)
            return Path(str(value)).name
        if kind == "checkbox":
            on = str(value).lower() in ("true", "yes", "1", "y", "checked")
            if on:
                await loc.check(force=True, timeout=3000)
            return "checked" if on else "unchecked"
        if kind == "select":
            opt = _pick_option(f.get("options") or [], str(value))
            if not opt:
                return None
            await loc.select_option(label=opt, timeout=3000)
            return opt
        if kind == "combobox":
            await loc.click(timeout=3000)
            query = str(value)
            await loc.fill(query, timeout=3000)
            opts, texts = await _visible_options(page, 3000)  # async typeaheads (places APIs)
            if not texts and "," in query:
                # Place searches often find nothing for "Houston, TX" but do for "Houston".
                query = query.split(",")[0].strip()
                await loc.fill(query, timeout=3000)
                opts, texts = await _visible_options(page, 3000)
            f["_seen"] = texts
            choice = _pick_option(texts, str(value)) if texts else None
            if not choice:
                # Typed text may not filter well ("United States" vs "USA"):
                # clear and scan the full option list.
                await loc.fill("", timeout=3000)
                await loc.press("ArrowDown")
                full_opts, full = await _visible_options(page, 1500)
                f["_seen"] = full or texts
                full_choice = _pick_option(full, str(value)) if full else None
                if full_choice:
                    opts, texts, choice = full_opts, full, full_choice
                elif texts:
                    # Restore the typed query and take the typeahead's top suggestion;
                    # the returned value makes the guess visible for review.
                    await loc.fill(query, timeout=3000)
                    opts, texts = await _visible_options(page, 3000)
                if not texts:
                    await page.keyboard.press("Escape")
                    return None
            pick = choice or texts[0]
            await opts.nth(texts.index(pick)).click(timeout=3000)
            return pick
        await loc.fill(str(value), timeout=3000)
        await loc.press("Tab")  # blur: suggestion-only boxes discard typed text here
        await page.wait_for_timeout(300)
        got = await loc.input_value()
        if got.strip() or kind != "text":
            return got
        # Cleared on blur: a location-style box that only keeps a picked suggestion.
        picked = await _pick_suggestion(page, loc, str(value))
        if picked:
            f["_suggested"] = True
        return picked
    except Exception as e:  # noqa: BLE001
        log.warning("fill failed for %r: %s", f.get("label"), e)
        return None


_SUGGESTIONS_JS = r"""(el) => {
  // Visible text-only elements near the input that look like suggestions.
  const junk = /no .* found|try (entering|another)|loading|searching/i;
  for (let p = el.parentElement, i = 0; p && i < 4; p = p.parentElement, i++) {
    // Stay inside this field's own widget: stop before reaching another field.
    if ([...p.querySelectorAll('input, select, textarea')].some(x =>
        x !== el && x.type !== 'hidden' && x.offsetParent)) break;
    const leaves = [...p.querySelectorAll('div, li, span, [role=option]')].filter(n =>
      n.offsetParent && n.children.length === 0 && (n.innerText || '').trim() && !junk.test(n.innerText) &&
      !n.closest('label > div:first-child'));
    if (leaves.length) {
      leaves.forEach((n, j) => n.setAttribute('data-jobmcp-sugg', String(j)));
      return leaves.map(n => n.innerText.trim());
    }
  }
  return [];
}"""


async def _pick_suggestion(page: Any, loc: Any, value: str) -> str | None:
    """Type into a suggestion box ("Houston" for "Houston, TX") and click the match."""
    query = value.split(",")[0].strip()
    await loc.click(timeout=3000)
    await loc.fill("", timeout=3000)
    await loc.press_sequentially(query, delay=40)
    texts: list[str] = []
    for _ in range(12):  # suggestions arrive from a places API
        await page.wait_for_timeout(250)
        texts = [t for t in await loc.evaluate(_SUGGESTIONS_JS) if _norm(t) != _norm(query)]
        if texts:
            break
    choice = _pick_option(texts, value) if texts else None
    if not choice:
        return None
    await page.locator(f'[data-jobmcp-sugg="{texts.index(choice)}"]').first.click(timeout=3000)
    await page.wait_for_timeout(300)
    return choice if (await loc.input_value()).strip() else None


PARSING_RE = re.compile(r"(analy[sz]ing|parsing|reading|processing) (your )?(resume|cv|file)", re.I)
_PARSING_JS = r"""(src) => { const rx = new RegExp(src, 'i');
  return [...document.querySelectorAll('body *')].some(n =>
    n.offsetParent && n.children.length === 0 && rx.test(n.innerText || '')); }"""


async def _settle_resume_parse(page: Any, timeout_ms: int = 20000) -> None:
    """Wait while the site reads the uploaded resume: it fills fields itself and would
    overwrite answers typed before it finishes."""
    await page.wait_for_timeout(800)
    for _ in range(timeout_ms // 500):
        if not await page.evaluate(_PARSING_JS, PARSING_RE.pattern):
            return
        await page.wait_for_timeout(500)


_VALUES_JS = r"""() => [...document.querySelectorAll('input[data-jobmcp], textarea[data-jobmcp]')]
  .filter(e => e.offsetParent && !['file', 'checkbox', 'radio', 'hidden'].includes(e.type) && e.value.trim())
  .map(e => [e.getAttribute('data-jobmcp'), e.value])"""


def _failure(f: dict[str, Any], value: Any) -> dict[str, Any]:
    """Why a field didn't fill, with the choices available so the answer can be fixed."""
    out: dict[str, Any] = {"field": f["label"]}
    opts = [o["label"] if isinstance(o, dict) else o for o in (f.get("options") or [])] or f.get("_seen") or []
    if opts:
        wanted = value if isinstance(value, list) else [value]
        ambiguous = {str(w): m for w in wanted if len(m := _option_matches(opts, str(_as_choice(w)))) > 1}
        if ambiguous:
            out["ambiguous"] = ambiguous  # several options fit; answer with the exact one
        else:
            out["options"] = opts[:40]
    return out


def cover_letter_name(job: dict[str, Any], profile: dict[str, Any]) -> str:
    """File name recruiters see, in the style of the resume's: 'JoshuaN_Resume (12).pdf'
    -> 'JoshuaN_CoverLetter_Drweng.docx'."""
    stem = re.sub(r"(\s*\(\d+\))+$", "", Path(profile.get("resume_path") or "").stem).strip()
    if re.search(r"r[eé]sum[eé]|\bcv\b", stem, re.I) and stem.lower() not in ("resume", "cv"):
        base = re.sub(r"r[eé]sum[eé]|\bcv\b", "CoverLetter", stem, count=1, flags=re.I)
    else:
        first, last = profile.get("first_name") or "", profile.get("last_name") or ""
        base = f"{first}{last[:1]}_CoverLetter" if first else "CoverLetter"
    company = re.sub(r"[^\w]+", "", (job.get("company") or "").title()) or "Company"
    base = re.sub(r"[^\w-]+", "_", base).strip("_")
    return f"{base}_{company}.docx"


def _write_cover_letter(job: dict[str, Any], text: str, profile: dict[str, Any]) -> Path:
    import docx
    d = docx.Document()
    for para in text.strip().split("\n\n"):
        d.add_paragraph(para.strip())
    out = db.data_dir() / "cover_letters"
    out.mkdir(exist_ok=True)
    p = out / cover_letter_name(job, profile)
    d.save(p)
    return p


def _public_fields(fields: list[dict[str, Any]], profile: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for f in fields:
        std, val = _standard_value(f, profile)
        item = {"key": f["key"], "label": f["label"], "kind": f["kind"], "required": f["required"]}
        if f.get("options"):
            item["options"] = [o["label"] if isinstance(o, dict) else o for o in f["options"]][:40]
        if std and std.startswith("cover"):
            item["cover_letter"] = True  # filled only when a letter is passed to fill_application
        elif std:
            item["auto"] = f"{std}={val!r}"
        out.append(item)
    return out


async def open_form(job: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    async with _lock:
        ctx = await _get_context()
        old = _sessions.pop(job["id"], None)
        if old:
            await old.page.close()
        page = await ctx.new_page()
        await page.goto(job["apply_url"], wait_until="domcontentloaded", timeout=45000)
        form_ready = "input[type=email], input[type=file], input[name*=name i], textarea"
        if not await _wait_for(page, form_ready, 15000):
            # Some boards show the posting first with an "Apply" button.
            btn = page.get_by_role("link", name=re.compile(r"apply", re.I)).or_(
                page.get_by_role("button", name=re.compile(r"apply", re.I)))
            if await btn.count():
                await btn.first.click()
                await _wait_for(page, form_ready, 10000)
        await page.wait_for_timeout(1000)  # let late-rendered custom questions mount
        fields = await page.evaluate(_ENUMERATE_JS)
        _sessions[job["id"]] = Session(page, job, fields)
    pub = _public_fields(fields, profile)
    out = {
        "job_id": job["id"], "url": page.url, "field_count": len(pub),
        "needs_answers": [f for f in pub if "auto" not in f and not f.get("cover_letter")],
        "auto_filled": [f for f in pub if "auto" in f],
    }
    cover = [f for f in pub if f.get("cover_letter")]
    if cover:
        out["cover_letter_fields"] = cover
        out["cover_letter_note"] = ("Filled only if you pass cover_letter (text) or "
                                    "cover_letter_path (the user's own file) to fill_application.")
    return out


# Where a Workday application is: the wizard's active step, and whether a sign-in,
# create-account or verify-your-email screen is showing.
_WORKDAY_STATE_JS = r"""() => {
  const q = id => document.querySelector(`[data-automation-id="${id}"]`);
  const active = q('progressBarActiveStep');
  const text = (document.body.innerText || '').slice(0, 20000);
  return {
    step: active ? active.innerText.replace(/\s+/g, ' ').trim() : null,
    sign_in_form: !!(q('signInContent') || q('signInFormo') || q('createAccountSubmitButton') ||
                     document.querySelector('input[type=password]')),
    verify_email: /verify (your )?(email|account)|verification (email|link)|check your (email|inbox)/i.test(text),
    start_page: !!(q('applyManually') || q('autofillWithResume')),
  };
}"""


def _signed_in(state: dict[str, Any]) -> bool:
    step = (state.get("step") or "").lower()
    on_signin_step = "sign in" in step or "create account" in step
    return bool(step) and not on_signin_step and not state.get("sign_in_form")


async def wait_for_signin(job_id: str, timeout_s: int) -> dict[str, Any]:
    """Watch an assisted (Workday) application until the user is past account creation,
    email verification and sign-in. Never reads the user's email or password."""
    sess = _sessions.get(job_id)
    if not sess or sess.page.is_closed():
        return {"signed_in": False, "state": "closed",
                "next": "The application window is closed. Call open_application again."}
    page, state = sess.page, {}
    deadline = asyncio.get_running_loop().time() + max(timeout_s, 1)
    while True:
        try:
            state = await page.evaluate(_WORKDAY_STATE_JS)
        except Exception:  # noqa: BLE001 - mid-navigation; try again
            state = {}
        if _signed_in(state):
            return {"signed_in": True, "step": state["step"], "url": page.url,
                    "next": "Signed in. The wizard is open at this step."}
        if asyncio.get_running_loop().time() >= deadline:
            break
        await page.wait_for_timeout(2000)
    if state.get("verify_email"):
        hint = ("Waiting for email verification. Click the link in Workday's email, then sign in "
                "in this browser window (the link may open in your normal browser instead).")
    elif state.get("sign_in_form"):
        hint = "Waiting for you to create the account or sign in."
    elif state.get("start_page"):
        hint = "Waiting for you to choose Apply Manually or Autofill with Resume."
    else:
        hint = "Still waiting."
    return {"signed_in": False, "step": state.get("step"), "url": page.url,
            "next": hint + " Call wait_for_signin again to keep waiting."}


async def open_assisted(job: dict[str, Any]) -> str:
    """Open an application page for the user to complete themselves (Workday:
    per-company account + multi-page wizard). Returns the page URL."""
    async with _lock:
        ctx = await _get_context()
        old = _sessions.pop(job["id"], None)
        if old and not old.page.is_closed():
            await old.page.close()
        page = await ctx.new_page()
        await page.goto(job["apply_url"], wait_until="domcontentloaded", timeout=45000)
        await page.bring_to_front()
        _sessions[job["id"]] = Session(page, job, [])
        return page.url


async def _screenshot(page: Any, job: dict[str, Any]) -> Path:
    """Full-page JPEG, small enough to hand back to the model inline."""
    shots = db.data_dir() / "screenshots"
    shots.mkdir(exist_ok=True)
    shot = shots / (re.sub(r"[^\w-]", "_", job["id"]) + ".jpg")
    await page.screenshot(path=str(shot), full_page=True, type="jpeg", quality=60)
    return shot


async def fill_assisted(job: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    """Workday: the user drives the wizard; this attaches the resume where the current
    step asks for one (Autofill with Resume, My Experience) and reports where things are.
    It never clicks Next or Submit."""
    sess = _sessions.get(job["id"])
    if not sess or sess.page.is_closed():
        return {"supported": "partial", "uploaded": None,
                "next": "The application window is closed. Call open_application first."}
    page = sess.page
    try:
        state = await page.evaluate(_WORKDAY_STATE_JS)
    except Exception:  # noqa: BLE001 - mid-navigation
        state = {}
    if not _signed_in(state) and not state.get("start_page"):
        return {"supported": "partial", "uploaded": None, "step": state.get("step"),
                "next": "Not signed in yet. Call wait_for_signin until the user is in."}
    resume = profile.get("resume_path")
    uploaded, note = None, None
    inputs = page.locator("input[type=file]")
    step_key = f"workday:{state.get('step')}"
    if not resume:
        note = "No resume on file; call load_resume."
    elif sess.uploaded.get(step_key) == resume:
        uploaded, note = Path(resume).name, "already attached on this step"
    elif await inputs.count():
        await inputs.first.set_input_files(resume, timeout=10000)  # works on hidden inputs
        sess.uploaded[step_key] = resume
        uploaded = Path(resume).name
        await _settle_resume_parse(page)
    else:
        note = "This step has no file upload."
    shot = await _screenshot(page, job)
    return {
        "supported": "partial", "step": state.get("step"), "uploaded": uploaded, "note": note,
        "screenshot": str(shot),
        "next": ("Workday's wizard is completed by the user: this tool only attaches the resume. "
                 "Have the user check what Workday read from it, press Save and Continue, and use "
                 "the profile to tell them what to enter on each step. After they submit, call "
                 "update_application(status='submitted')."),
    }


async def fill_form(job: dict[str, Any], profile: dict[str, Any], answers: dict[str, Any],
                    cover_letter: str | None, submit: bool,
                    cover_letter_path: str | None = None) -> dict[str, Any]:
    sess = _sessions.get(job["id"])
    if not sess or sess.page.is_closed():
        await open_form(job, profile)
        sess = _sessions[job["id"]]
    page = sess.page
    filled, failed, unanswered_required, skipped = [], [], [], []
    if cover_letter_path:
        # The user's own file: uploaded as is, and its text used for paste-in boxes.
        from .resume import extract_text
        cover_file = Path(cover_letter_path)
        cover_letter = cover_letter or extract_text(cover_file)
    else:
        cover_file = _write_cover_letter(job, cover_letter, profile) if cover_letter else None

    # Files first, then let the site finish reading the resume before typing anything.
    ordered = sorted(sess.fields, key=lambda f: f["kind"] != "file")
    filled_keys: set[str] = set()
    parse_pending = False
    for f in ordered:
        if parse_pending and f["kind"] != "file":
            await _settle_resume_parse(page)
            parse_pending = False
        std, val = _standard_value(f, profile)
        value = _match_answer(f, answers)
        if value is None:
            if std == "cover_letter_file":
                value = str(cover_file) if cover_file else None
            elif std == "cover_letter_text":
                value = cover_letter
            else:
                value = val
        if value in (None, ""):
            if f["required"]:
                unanswered_required.append(f["label"])
            elif std and std.startswith("cover"):
                skipped.append({"field": f["label"], "reason": "no cover letter supplied"})
            continue
        if f["kind"] == "file" and sess.uploaded.get(f["key"]) == str(value):
            # ATS widgets swap the file input for a "name.pdf  x" chip after upload, so a
            # second fill (to fix one answer) must not try to upload again.
            filled.append({"field": f["label"], "value": Path(str(value)).name, "note": "already attached"})
            filled_keys.add(f["key"])
            continue
        got = await _fill_field(page, f, value)
        if got is not None and f["kind"] == "file":
            sess.uploaded[f["key"]] = str(value)
            parse_pending = True
        if got is None:
            failed.append(_failure(f, value))
        else:
            filled_keys.add(f["key"])
            entry = {"field": f["label"], "value": got}
            asked = ", ".join(str(_as_choice(v)) for v in (value if isinstance(value, list) else [value]))
            if ((f["kind"] in ("select", "combobox", "radio", "checkbox_group", "button_group")
                 or f.pop("_suggested", False)) and _norm(got) != _norm(asked)):
                entry["requested"] = value  # fuzzy pick: confirm with the user
            filled.append(entry)
        await page.wait_for_timeout(150)

    if parse_pending:
        await _settle_resume_parse(page)
    # Values the site put in by itself (resume parsers guess "current company" etc.).
    labels = {f["key"]: f["label"] for f in sess.fields}
    set_by_site = [{"field": labels[k], "value": v} for k, v in await page.evaluate(_VALUES_JS)
                   if k in labels and k not in filled_keys]

    shot = await _screenshot(page, job)

    result: dict[str, Any] = {
        "filled": filled, "failed": failed, "unanswered_required": unanswered_required,
        "screenshot": str(shot), "cover_letter_file": str(cover_file) if cover_file else None,
        "submitted": False,
    }
    if skipped:
        result["skipped"] = skipped
    if set_by_site:
        # Not from the profile or answers: check each with the user, and overwrite or
        # clear wrong ones by answering those fields.
        result["set_by_site"] = set_by_site
    if not submit:
        result["next"] = ("Form filled in the open browser window. Review it, fix anything listed in "
                          "failed/unanswered_required, then press Submit yourself (or call "
                          "fill_application again with submit=true).")
        return result
    if unanswered_required or failed:
        result["next"] = "Not submitting: required fields are unanswered or failed to fill."
        return result

    btn = page.locator("button[type=submit], input[type=submit]").or_(
        page.get_by_role("button", name=re.compile(r"submit", re.I)))
    if not await btn.count():
        result["next"] = "No submit button found; submit manually in the browser."
        return result
    await btn.last.click()
    try:
        await page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:  # noqa: BLE001
        pass
    await page.wait_for_timeout(2000)
    body = await page.inner_text("body")
    result["submitted"] = bool(SUCCESS_RE.search(body))
    result["next"] = ("Submission confirmed by the page." if result["submitted"] else
                      "Clicked submit but saw no confirmation — check the browser for validation "
                      "errors or a CAPTCHA.")
    return result


async def close_form(job_id: str) -> bool:
    sess = _sessions.pop(job_id, None)
    if sess and not sess.page.is_closed():
        await sess.page.close()
        return True
    return False


async def shutdown() -> None:
    global _pw, _context
    for jid in list(_sessions):
        await close_form(jid)
    if _context:
        await _context.close()
    if _pw:
        await _pw.stop()
    _pw = _context = None
