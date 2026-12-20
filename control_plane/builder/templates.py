"""What an agent is made from: kinds of business, jobs, and what to ask callers (§11.2 B2).

Data only. The dashboard translates ids it knows; everything here is the English text.
"""

from __future__ import annotations

from dataclasses import dataclass

from control_plane.builder.schemas import BuilderTemplate, Industry, Purpose
from core.config.enums import AgentRole, CaptureType
from core.config.schemas import CaptureField

T = CaptureType


def _field(name: str, label: str, description: str, type: CaptureType = T.STRING, **more) -> CaptureField:
    return CaptureField(name=name, label=label, description=description, type=type, **more)


CAPTURE: dict[str, CaptureField] = {
    f.name: f
    for f in (
        _field("caller_name", "Name", "the caller's full name", required=True, maps_to="name"),
        _field("reason_for_call", "Reason for call", "why they called, in a few words", required=True),
        _field("callback_number", "Callback number", "only if different from the number they called from", T.PHONE),
        _field("preferred_time", "Preferred time", "the day and time they asked for, in their words"),
        _field("email", "Email", "their email address, if given", T.EMAIL, maps_to="email"),
        _field("student_name", "Student's name", "the name of the student the call is about"),
        _field("course", "Class or course", "the class or course they are interested in"),
        _field("symptoms", "Problem", "what is troubling the patient, in their own words"),
        _field("is_new_patient", "New patient", "true if they have not visited before", T.BOOLEAN),
        _field("property_type", "Property wanted", "flat, plot, shop or other, with the size if given"),
        _field("area", "Area", "the locality they want or live in"),
        _field("budget", "Budget", "the budget they mentioned, in their words"),
        _field("product", "Product", "the product or order they are asking about"),
        _field("order_number", "Order number", "the order or bill number, if given"),
        _field("service_needed", "Service needed", "the work they want done"),
        _field("address", "Address", "where the work is to be done"),
        _field("payment_date", "Payment date", "when they said they will pay", T.DATE),
        _field("needs_follow_up", "Needs follow-up", "true if somebody has to call them back", T.BOOLEAN),
    )
}


@dataclass(frozen=True)
class Industrial:
    """A kind of business: what its callers want and what its agent must not do."""

    template: BuilderTemplate
    steps: tuple[str, ...] = ()


def _template(
    id: Industry, name: str, description: str, purposes: list[Purpose], capture: list[str], *steps: str
) -> Industrial:
    return Industrial(
        BuilderTemplate(
            id=id, industry=id, name=name, description=description, purposes=purposes,
            capture_fields=["caller_name", "reason_for_call", *capture, "callback_number"],
        ),
        steps,
    )


#: The first purpose is the one assumed when the owner names none.
TEMPLATES: dict[str, Industrial] = {
    t.template.id: t
    for t in (
        _template(
            "education", "School or coaching",
            "Answers parents and students about admissions, courses and timings, and books a visit.",
            ["lead_qualification", "receptionist", "appointments", "reminders"],
            ["student_name", "course", "preferred_time"],
            "Ask which class or course they are interested in, and for whom.",
            "Offer a visit or a call with the admissions team.",
            "Never promise admission, marks, a seat or a discount.",
        ),
        _template(
            "clinic", "Clinic or hospital",
            "Takes appointment requests, answers simple questions and spots urgent cases.",
            ["appointments", "receptionist", "reminders"],
            ["symptoms", "is_new_patient", "preferred_time"],
            "Ask whether the patient has visited before.",
            "Never give medical advice or a diagnosis. Say the doctor will discuss it at the visit.",
            "If it sounds like an emergency, tell them to call 112 or go to the nearest hospital now.",
        ),
        _template(
            "real_estate", "Property and real estate",
            "Finds out what buyers and tenants want, their area and budget, and sets up a site visit.",
            ["lead_qualification", "appointments", "receptionist"],
            ["property_type", "area", "budget", "preferred_time"],
            "Ask whether they want to buy or rent, which area, and what budget they have in mind.",
            "Offer a site visit.",
            "Never promise a price, a loan, a possession date or a return on investment.",
        ),
        _template(
            "retail", "Shop or online store",
            "Helps customers with products, orders and returns, and passes problems to your team.",
            ["support", "receptionist", "lead_qualification"],
            ["product", "order_number"],
            "Ask which product or order the call is about.",
            "You cannot see stock or orders. Say the team will check and call back.",
        ),
        _template(
            "services", "Service business",
            "Takes booking requests for repairs, salon, cleaning, travel and other services.",
            ["appointments", "receptionist", "support", "collections", "reminders"],
            ["service_needed", "address", "preferred_time"],
            "Ask what work is needed and where.",
            "Never promise an arrival time or a final price.",
        ),
        _template(
            "other", "Any other business",
            "Works from your own description: answers, finds out what the caller needs and takes a message.",
            ["receptionist", "lead_qualification", "appointments", "support", "collections", "reminders"],
            ["preferred_time"],
        ),
    )
}


@dataclass(frozen=True)
class Job:
    title: str
    role: AgentRole
    goal: str
    steps: tuple[str, ...]
    #: The agent places the calls.
    calls_out: bool = False


JOBS: dict[Purpose, Job] = {
    "receptionist": Job(
        "Reception", AgentRole.RECEPTIONIST,
        "Find out what the caller needs, answer it from what you know about the business, "
        "and take their details so the business can follow up.",
        ("Find out who is calling and what they need before going into detail.",),
    ),
    "lead_qualification": Job(
        "Enquiries", AgentRole.LEAD_QUALIFICATION,
        "Answer the caller's questions, find out how serious and how soon their need is, and agree on a next step.",
        (
            "Answer their question first, then ask about their need, their timing and their budget, one at a time.",
            "End with one clear next step.",
        ),
    ),
    "appointments": Job(
        "Appointments", AgentRole.APPOINTMENT_SETTER,
        "Take down the caller's appointment request with a day and time, so the business can confirm it.",
        (
            "Ask which day and time suits them, and read it back.",
            "You cannot see the calendar. Say the request is noted and the team will confirm it.",
        ),
    ),
    "support": Job(
        "Support", AgentRole.SUPPORT,
        "Understand the customer's problem, help with what you know, and pass on the rest with all the details.",
        (
            "Let them explain the problem, then repeat it in one sentence to confirm.",
            "If you cannot solve it, take the details and say the team will call back.",
        ),
    ),
    "collections": Job(
        "Payments", AgentRole.COLLECTIONS,
        "Politely remind the customer about a due payment and note when they will pay.",
        (
            "Make sure you are speaking to the right person before mentioning any payment.",
            "Ask when they can pay and note the date. Never threaten or shame anyone.",
            "Never ask for card numbers, OTPs or passwords.",
        ),
        calls_out=True,
    ),
    "reminders": Job(
        "Reminders", AgentRole.CUSTOM,
        "Remind the customer, confirm whether it still suits them, and note any change they ask for.",
        ("Say what the reminder is about in one sentence, and ask whether it still suits them.",),
        calls_out=True,
    ),
}


def templates() -> list[BuilderTemplate]:
    return [t.template for t in TEMPLATES.values()]
