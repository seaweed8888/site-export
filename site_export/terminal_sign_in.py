"""Fill in a sign-in page from the terminal, one screen at a time."""

import re
from getpass import getpass
from urllib.parse import urlsplit

from playwright.sync_api import Error as BrowserError

# List what a person could fill in or press, and mark each element so that step() can find it again.
SCREEN = r"""() => {
  const visible = element => {
    const box = element.getBoundingClientRect();
    return box.width > 1 && box.height > 1 && box.right > 0 && box.bottom > 0 && !element.disabled
      && element.tabIndex >= 0 && !element.closest('[aria-hidden=true]')
      && getComputedStyle(element).visibility === 'visible';
  };
  const clean = text => (text || '').replace(/\s+/g, ' ').trim().slice(0, 80);
  const mark = (element, name) => element.setAttribute('data-site-export', name);
  document.querySelectorAll('[data-site-export]').forEach(element => element.removeAttribute('data-site-export'));
  const inputs = [...document.querySelectorAll('input')].filter(element =>
    /^(text|email|tel|number|password|url)$/.test(element.type) && !element.readOnly && visible(element));
  const fields = [];
  const add = (element, field) => { mark(element, `field-${fields.length}`); fields.push(field); };
  const boxes = inputs.filter(element => element.maxLength === 1);
  const split = boxes.length > 3;  // a code with one box for each character
  if (split) add(boxes[0], {label: 'Code', secret: false, split, filled: boxes.every(box => box.value)});
  for (const element of inputs) {
    if (split && element.maxLength === 1) continue;
    const label = element.getAttribute('aria-label') || element.labels?.[0]?.innerText || element.placeholder || element.name;
    add(element, {label: clean(label) || element.type, secret: element.type === 'password', split: false,
                  filled: Boolean(element.value)});
  }
  const choices = [];
  for (const element of document.querySelectorAll('button, input[type=submit], input[type=button], [role=button], a[href]')) {
    const text = clean(element.innerText || element.value || element.getAttribute('aria-label'));
    if (!text || choices.length === 15 || !visible(element)) continue;
    mark(element, `choice-${choices.length}`);
    choices.push(text);
  }
  return {text: document.body.innerText.slice(0, 2000), fields, choices};
}"""


def ask_line(prompt, secret=False):
    try:
        return (getpass if secret else input)(prompt).strip()
    except EOFError:
        return ""


def printable(text):
    """Keep a page from sending control codes to the terminal."""
    return "".join(character for character in text if character.isprintable())


class TerminalSignIn:
    """Ask for each field in the terminal. Nothing typed here is saved."""

    def __init__(self, context):
        self.context = context
        self.seen = None
        self.answered = None
        self.quiet = 0

    def step(self):
        """Handle the current screen once it stops changing. Return False if the person wants the live view."""
        if not self.context.pages:
            return True
        page = self.context.pages[-1]
        try:
            screen = page.evaluate(SCREEN)
            key = (page.url, str([field["label"] for field in screen["fields"]]), str(screen["choices"]))
            self.quiet = self.quiet + 1 if key == self.seen else 0
            self.seen = key
            # Give a screen that was just submitted longer to change before asking again.
            if self.quiet < (50 if key == self.answered else 8) or not (screen["fields"] or screen["choices"]):
                return True
            self.quiet = 0
            self.answered = key
            return self._ask(page, screen)
        except BrowserError:
            return True  # the page is between documents

    def _ask(self, page, screen):
        print(f"\n--- {urlsplit(page.url).hostname} ---")
        lines = [line for line in map(str.strip, map(printable, screen["text"].splitlines())) if line]
        print("\n".join(line[:160] for line in lines[:14]), flush=True)
        empty = [field for field in screen["fields"] if not field["filled"]]
        last = None
        for index, field in enumerate(screen["fields"]):
            if field["filled"] and empty:
                continue
            value = ask_line(f"{printable(field['label'])}: ", field["secret"])
            if not value:
                last = None
                break
            last = page.locator(f"[data-site-export=field-{index}]")
            if field["split"]:
                last.click()
                page.keyboard.type(value, delay=30)
            else:
                last.fill(value)
        if last:
            page.keyboard.press("Enter") if screen["fields"][-1]["split"] else last.press("Enter")
            return True
        for number, choice in enumerate(screen["choices"], 1):
            print(f"  {number}. {printable(choice)}")
        answer = ask_line("Type a number to choose it, paste a link from your email, type 'link' to finish in your "
                          "browser, or press Enter to check again: ")
        if answer.lower() == "link":
            return False
        if answer.isdecimal() and 0 < int(answer) <= len(screen["choices"]):
            page.locator(f"[data-site-export=choice-{int(answer) - 1}]").click(timeout=5000)
        elif re.match(r"https?://", answer, re.I):
            page.goto(answer, wait_until="commit")
        return True
