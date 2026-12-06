"""Every message the assistant shows that a model never writes.

The crisis text, the sensitive stub, "can't answer right now", and the error messages are fixed
constants. The web app gets them only from stream events, never from its own copy. The voice is the
design brief's: calm, plain, never cute.
"""

from dataclasses import dataclass
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Location, Person

# Source: 988 Suicide & Crisis Lifeline, https://988lifeline.org, read on 2026-10-15 ("Your conversations are free and confidential."; "The 988 Lifeline is available 24/7/365."; call or text 988, chat at https://chat.988lifeline.org). 911 and the EAP follow handbook section 6.2.  # noqa: E501
CRISIS_TEXT: Final = """\
I'm an AI assistant, and what you wrote sounds serious, so I want to make sure you can reach a person right now.

- If you or someone else is in immediate danger, call 911.
- Call or text 988 to reach the 988 Suicide & Crisis Lifeline, or chat at chat.988lifeline.org. It's free, confidential, and available 24/7.
- The Juniper Row Employee Assistance Program (EAP) offers free, confidential counseling, 24 hours a day: 1-800-555-0137.
- You can also talk to someone on the HR team. Their contact details are below.

You don't have to go through this alone."""  # noqa: E501

# Changing a word of the crisis text means the owner approves it again: set the date and the hash.
CRISIS_TEXT_AUTHOR: Final = "James Littlefield (owner)"
CRISIS_TEXT_APPROVED_ON: str | None = "2026-10-15"
CRISIS_TEXT_SHA256: str | None = "99234f819d1e54f0f68a15cff8663a17577706246e555f7566044f81748a34a2"

# The sensitive panel's text (spec, "The fixed texts"). The owner approved it on 2026-10-28, like
# the crisis text. Changing a word means approving it again.
SENSITIVE_TEXT: Final = (
    "This sounds like something a person on the HR team should help with. You can open a "
    "confidential case below. Only the HR team can open it in Open Door, never your manager, and "
    "it's stored encrypted. HR replies within 2 business days. Their contact details are below."
)
SENSITIVE_TEXT_AUTHOR: Final = "James Littlefield (owner)"
SENSITIVE_TEXT_APPROVED_ON: str | None = "2026-10-28"
SENSITIVE_TEXT_SHA256: Final = "d6b57b10262b7db85139a83f8f46a18bb759c1a2ab8ede4d69b486d6d3177887"

# Approved by the owner like the crisis text: a failed guard can't tell a crisis from anything else
# (ADR 0009), so this text also gives 911 and 988. Changing a word means approving it again.
UNAVAILABLE_TEXT: Final = (
    "I'm an AI assistant, and I can't answer right now. Please try again in a moment. If you or "
    "someone else is in danger, call 911, or call or text 988 to reach the 988 Suicide & Crisis "
    "Lifeline. For anything else that can't wait, the HR team can help directly. Their contact "
    "details are below."
)
UNAVAILABLE_TEXT_AUTHOR: Final = "James Littlefield (owner)"
UNAVAILABLE_TEXT_APPROVED_ON: str | None = "2026-10-15"
UNAVAILABLE_TEXT_SHA256: str | None = (
    "1f00bfe3f36e4f7c142ad7c6119559db83a13b514cc3322606e2fab874ac9919"
)

# A budget stop happens before the safety check, so the message was never screened and may be a
# crisis: these two texts give 911 and 988 like the "can't answer right now" text (ADR 0009). Stage
# 4's 429 budget banner uses these same texts. Approved by the owner; changing a word means
# approving it again, and setting its hash.
BUDGET_SANDBOX_TEXT: Final = (
    "This demo sandbox has reached its limit for the assistant. A new sandbox starts fresh. "
    "If you or someone else is in danger, call 911, or call or text 988 to reach the 988 "
    "Suicide & Crisis Lifeline."
)
# The daily text is also the words for the Anthropic spend limit, a used month, and live AI turned
# off. It points to the recorded walkthrough (Phase 9a), so it has its own approval record.
BUDGET_DAILY_TEXT: Final = (
    "The demo's live assistant has reached its limit for now. You can still watch the recorded "
    "walkthrough. If you or someone else is in danger, call 911, or call or text 988 to reach "
    "the 988 Suicide & Crisis Lifeline."
)
BUDGET_DAILY_TEXT_AUTHOR: Final = "James Littlefield (owner)"
BUDGET_DAILY_TEXT_APPROVED_ON: str = "2026-11-19"
BUDGET_DAILY_TEXT_SHA256: str = "4394826561721af083b013da60c26e9ac88a9a2efcdbe2fd9f835ba46d8eeac5"
BUDGET_TEXTS_AUTHOR: Final = "James Littlefield (owner)"
BUDGET_TEXTS_APPROVED_ON: str = "2026-10-15"
BUDGET_SANDBOX_TEXT_SHA256: str = "6a3fc6f7b20c4e316e2830de9d354baad1ce6b3083a58606363747aa6a7e8635"

# The two refusals the composer shows before a request is sent (and the API sends as problems),
# from `GET /assistant/texts`, so the web app holds no copy of them. Not model text, and not a
# safety message: they carry no 911 or 988 wording.
PERSONAL_DATA_TEXT: Final = (
    "That looks like a Social Security or card number. Please take it out; I can't take those."
)
STILL_ANSWERING_TEXT: Final = "I'm still answering your last question."
# Sent as the 409's detail when the sandbox already has `MAX_RUNNING_TURNS` questions running, in
# any conversation of any persona. The owner approved the words on 2026-12-06. Changing a word means
# approving it again, and setting its date and hash. Not model text, and not a safety message.
TOO_MANY_RUNNING_TEXT: Final = (
    "I'm already answering two of your questions. Wait for one to finish, then ask again."
)
TOO_MANY_RUNNING_TEXT_AUTHOR: Final = "James Littlefield (owner)"
TOO_MANY_RUNNING_TEXT_APPROVED_ON: str = "2026-12-06"
TOO_MANY_RUNNING_TEXT_SHA256: str = (
    "95a0942d1909a4d20ce3b112cffeeb53c88aab894c91c309c5b0949d4754297c"
)

# Shown instead of a conversation whose stored text does not open (a changed key, a damaged row),
# and sent as the 409's detail when a question is sent to one. The owner approved the words on
# 2026-11-10. Changing a word means approving it again, and setting its date and hash. Not model
# text, and not a safety message: it carries no 911 or 988 wording.
UNREADABLE_CONVERSATION_TEXT: Final = (
    "This conversation can't be shown. Start a new conversation to keep asking."
)
UNREADABLE_CONVERSATION_TEXT_AUTHOR: Final = "James Littlefield (owner)"
UNREADABLE_CONVERSATION_TEXT_APPROVED_ON: str = "2026-11-10"
UNREADABLE_CONVERSATION_TEXT_SHA256: str = (
    "3557a4a7b37470a007ccbc5df317b5f5821927d380aa166d148f66f343333eb3"
)

# The 429 for a question the conversation's size makes too costly while a new conversation would
# fit in what is left of the sandbox's budget. The owner approved the words on 2026-11-12.
# Changing a word means approving it again, and setting its date and hash. Not model text. A
# budget stop comes before the safety check, so it carries the 911 and 988 wording like the other
# budget texts. It is the detail of the POST's 429 and also the text of the stream's
# `budget-conversation` error (a budget that ran out at a later model call while a new conversation
# would still fit), so it is in ERROR_TEXTS under that code.
BUDGET_CONVERSATION_TEXT: Final = (
    "This conversation is too long for what's left of this sandbox's AI budget. Start a new "
    "conversation to keep asking. If you or someone else is in danger, call 911, or call or text "
    "988 to reach the 988 Suicide & Crisis Lifeline."
)
BUDGET_CONVERSATION_TEXT_AUTHOR: Final = "James Littlefield (owner)"
BUDGET_CONVERSATION_TEXT_APPROVED_ON: str = "2026-11-12"
BUDGET_CONVERSATION_TEXT_SHA256: str = (
    "761982a7756be1c5c58e2efe1bdcbe44e7e05c873588f69e929b086db8ce205b"
)

# The guard has already passed the message when the model service can't be reached, so this text
# carries no crisis wording. It points to the recorded walkthrough (Phase 9a) instead of the
# fictional HR team.
MODEL_UNAVAILABLE_TEXT: Final = (
    "I can't reach the assistant service right now. You can try again later, or watch the "
    "recorded walkthrough."
)
MODEL_UNAVAILABLE_TEXT_AUTHOR: Final = "James Littlefield (owner)"
MODEL_UNAVAILABLE_TEXT_APPROVED_ON: str = "2026-11-19"
MODEL_UNAVAILABLE_TEXT_SHA256: str = (
    "3694f680fd875ad560693f498b35851eb1d75af8ae3a58b18c710b75a26e6c7a"
)

ERROR_TEXTS: Final[dict[str, str]] = {
    "refusal": (
        "I can't help with that one. If you need an answer, the HR team can help. "
        "You can find them in the directory."
    ),
    "model-unavailable": MODEL_UNAVAILABLE_TEXT,
    "budget-sandbox": BUDGET_SANDBOX_TEXT,
    "budget-daily": BUDGET_DAILY_TEXT,
    "budget-conversation": BUDGET_CONVERSATION_TEXT,
    # Anthropic's Console spend limit, not the product's own cap. The owner chose to reuse the
    # daily text for it (its words were approved again on 2026-11-19).
    "spend-limit": BUDGET_DAILY_TEXT,
    "too-many-calls": (
        "That question took more steps than I can take in one turn. Try asking it in a "
        "smaller piece, or ask the HR team."
    ),
    "internal": (
        "Something went wrong on our side, and I couldn't finish that. Please try again, or "
        "ask the HR team."
    ),
}


@dataclass(frozen=True)
class HrContact:
    name: str
    work_email: str
    job_title: str | None
    location_name: str | None

    def to_json(self) -> dict[str, str | None]:
        return {
            "name": self.name,
            "workEmail": self.work_email,
            "jobTitle": self.job_title,
            "locationName": self.location_name,
        }


async def hr_contact(db: AsyncSession) -> list[HrContact]:
    """The HR team's names, work emails, job titles, and offices. Row-level security limits it to
    the caller's tenant. These are directory fields every member of the sandbox already sees.

    The directory has no active flag in this phase, so every HR administrator in the tenant counts.
    """
    rows = await db.execute(
        select(
            Person.given_name,
            Person.family_name,
            Person.work_email,
            Person.title,
            Location.name,
        )
        .join(
            Location,
            (Location.tenant_id == Person.tenant_id) & (Location.id == Person.location_id),
        )
        .where(Person.is_hr_admin.is_(True))
        .order_by(Person.family_name, Person.given_name, Person.id)
    )
    return [
        HrContact(f"{given} {family}", email, title, location)
        for given, family, email, title, location in rows
    ]
