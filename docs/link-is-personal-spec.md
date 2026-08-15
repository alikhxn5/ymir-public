# Spec: "this link is yours" — stated in the interface, with the real stakes

Owner request, 2026-07-30: tell guests inside the chat interface not to
forward their link, and make sure they understand what actually happens
if they do.

## What a link-holder can really do (verified in the route table)

The token IS the identity. There is no password and no second factor, so
anyone holding the link is that guest as far as the system is concerned:

| Route | What a stranger with the link gets |
|---|---|
| `GET /gapi/history` | Reads the entire stored conversation |
| `POST /gapi/send` | Writes new messages AS them, into their transcript |
| `POST /gapi/relay` | Texts Alikhan's actual phone AS them |
| `POST /gapi/forget` | Permanently erases everything, needs only `confirm: true` |

So all three properties fall at once, and the last two are the ones
people do not expect:

- **Confidentiality** — every word they have written is readable.
- **Integrity** — a stranger can put words in their mouth, to Alikhan,
  on his phone, under their name. He has no way to tell the difference.
- **Availability** — a stranger can destroy their whole history in two
  taps, and there is no undo and no backup (guest data is deliberately
  excluded from iCloud sync).

Posting the link anywhere public makes all of that available to anyone
who finds it.

## 1. Persistent line in the chat page

With the always-visible disclosure line naming Alikhan, NOT inside the
collapsed terms panel. Same weight and contrast.

    This link is yours alone. Anyone you send it to can read everything
    here, write messages as you, and delete all of it.

Three verbs, escalating, no jargon. "Write messages as you" is the one
that makes people stop, because it is the one they have not considered.

## 2. Terms text

Under whatever section covers what is stored:

    Your link is your key. There's no password, so the link is the only
    thing that proves it's you. Anyone who opens it lands in your
    conversation: they can read all of it, send messages that look like
    they came from you, message Alikhan as you, and delete your whole
    history for good. Please don't forward it or post it anywhere. If
    you think someone else has it, tell Alikhan and he'll give you a new
    one.

The closing clause matters. Someone who already forwarded it needs a way
to fix it that does not require admitting fault.

## 3. First-run welcome

One line, after the examples, before the closing invitation:

    One thing worth knowing: this link is your key. Anyone who opens it
    can read everything here and write as you, so keep it to yourself.

## 4. Rotation must actually work

The terms now promise a replacement link. Verify end to end: change a
guest's token in the roster, confirm the OLD cookie stops
authenticating, confirm the new link works. If a stale cookie still
authenticates after rotation, rotation is cosmetic, the promise is false,
and the sentence must come out until it is true. Report which it is.

## Tests

- The persistent line is present in served guest HTML for both tiers and
  is outside any element that starts hidden or collapsed.
- The terms contain the personal-link clause; the consent version or
  hash changes so existing guests re-consent.
- The welcome line appears in the first-run message and only there.
- Rotation: after a roster token change the old cookie fails auth and
  the new link succeeds. This test is the one that decides whether the
  terms sentence is honest.

## Note for whoever applies this

guestweb.py and guestui/index.html were under concurrent edit by the
relay agent when this was written. Re-read both first; line numbers in
earlier specs are stale.
