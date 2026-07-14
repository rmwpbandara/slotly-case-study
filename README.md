# Slotly — WhatsApp AI Booking Platform

A multi-tenant booking platform for salons and spas in Sri Lanka. Customers book, cancel, and reschedule appointments by chatting with an AI agent on WhatsApp — in Sinhala or English. Each business gets a branded public storefront, a staff dashboard, and automatic WhatsApp notifications.

It's running in production right now, with a real salon and real customers.

> **This repo is a case study, not the source code.** The platform is closed-source, so this page explains the architecture, my role in it, and the problems I solved — plus a few real code excerpts from code I wrote. Full commit history and a code walkthrough available on request.

Built with one partner over about 4 months. **I led the core API, the tenant web app, and the admin app — roughly 74–98% of the commits in each ([verified below](#my-role)).** My partner, [Udana Methmal](https://github.com/methmal59), led the AI conversation service — his companion case study covers that side: [methmal59/slotly-booking-platform](https://github.com/methmal59/slotly-booking-platform).

---

## Try it yourself 💬

Message the demo salon on WhatsApp: **+94 72 328 9213**

Try something like *"I want to book a haircut tomorrow at 2pm"* — or type in Sinhala. Every step also comes with tappable buttons and lists.

Storefront and dashboard demo: available on request.

---

## At a glance

| | |
|---|---|
| **Status** | In production with a live salon (real customers, daily bookings) |
| **Services** | 4 separately deployed services: core API, AI chatbot, tenant web app, admin app |
| **My role** | Led the core API (multi-tenancy, auth, booking engine), tenant web app, and admin app; contributed to the AI service |
| **Multi-tenancy** | One MySQL schema per business, with its own encrypted credentials |
| **Tests** | 1,400+ automated tests across the platform; 200+ in the core API alone |
| **Stack** | FastAPI + async SQLAlchemy + MySQL + Redis · Next.js + TypeScript · LangGraph + Gemini |

## Why this exists

Small salons here take bookings over the phone or by hand-answering WhatsApp messages. Appointments live in a notebook or in the manager's head — so double-bookings happen, nobody sends reminders, and messages after closing time just sit there.

Off-the-shelf booking SaaS doesn't fit this market: English-only, priced in dollars, and built around "download our app." Sri Lankan customers are already on WhatsApp, and many prefer Sinhala. So the booking experience had to live inside WhatsApp — backed by real multi-tenant infrastructure so any salon can onboard with its own data, branding, and WhatsApp number.

## Architecture

```
                    ┌──────────────────────────────────┐
                    │            Core API                │
                    │   FastAPI · async SQLAlchemy       │
                    │   MySQL (schema per tenant)        │
                    └───┬──────────┬──────────┬──────────┘
        platform JWT    │          │ tenant   │ shared-secret
                        │          │ JWT      │ service auth
              ┌─────────▼───┐      │     ┌────▼──────────────┐
              │  Platform   │      │     │   AI Service      │
              │  Admin SPA  │      │     │ FastAPI+LangGraph │
              │  (Next.js)  │      │     │ + Gemini + Redis  │
              └─────────────┘      │     └────┬──────────────┘
                            ┌──────▼──────┐   │  WhatsApp Cloud API
                            │ Tenant Web  │   │  (Meta) ⇄ customers
                            │  (Next.js)  │   │
                            └─────────────┘   └─ staff notifications
```

Four services, four repos, four independent deploy pipelines (GitHub Actions → VPS/PM2, Render, Vercel). The core API is the hub: it owns all data, both auth systems, and the booking rules. The AI service never touches a database — every read and write goes through the API over HTTP.

## Design decisions I'd defend in an interview

**One MySQL schema per business.** Not row-level `tenant_id` filtering — each business gets its own schema with its own encrypted database credentials. A query bug in one tenant's context physically can't read another tenant's data. The cost is managing N schemas: connection pooling per tenant, credential decryption on demand, and a migration tool that applies changes across every schema. I built all three. See [`excerpts/tenant_database.py`](excerpts/tenant_database.py).

**Reschedule is a supersede, not an edit.** The naive version (cancel old, book new) can fail halfway and leave the customer with nothing. Instead the API creates the replacement booking first — reusing every validation the normal booking path has — then retires the original, all in one transaction. Any failure rolls back and leaves the original untouched. And when a salon requires staff approval, the original stays active as the customer's safety net until staff approve the replacement; a declined request never costs them their existing slot. See [`excerpts/atomic_reschedule.py`](excerpts/atomic_reschedule.py).

**Migrations are recorded only when every tenant succeeds.** The migration runner applies each change across all tenant schemas. If even one schema fails, the migration stays unrecorded so the next deploy retries it everywhere — migrations are idempotent, so already-migrated schemas are a no-op. Recording on partial success would silently mark a broken migration "done" and skip it forever. See [`excerpts/tenant_migrations.py`](excerpts/tenant_migrations.py).

**Two fully separate auth systems.** Platform-admin JWTs and per-tenant JWTs, with separate issuance, separate middleware, and separate permission models. A tenant token can't touch platform routes, and one browser can hold sessions for several businesses at once (a manager who runs two salons is a real case here).

**The AI service holds no database credentials.** It's the most exposed service — public webhooks from Meta — so it gets the smallest blast radius. All business data flows through dedicated internal API endpoints under shared-secret service auth, each scoped to exactly what the bot needs.

**The booking engine enforces the business's rules, not the caller's.** Auto-accept vs. approval queues, booking-notice limits, working hours, staff leave — all enforced inside the API's booking path, so the storefront, the dashboard, and the AI bot can't disagree about what's allowed.

## Bugs that only production teaches you

All from real usage, all fixed in code I own, all shipped with regression tests:

- **A reschedule collided with itself.** Moving a booking failed its own availability check — "that time is taken" — taken by the very appointment being moved. Fix: availability checks during a reschedule now exclude the appointment being superseded.
- **Bookings auto-assigned themselves to admins.** When no staff member was picked, assignment fell to a default user — which could be an admin login that isn't a real stylist. Customers saw appointments "with" someone who doesn't cut hair. Fix: auto-assignment now draws only from actual bookable staff.
- **A migration that failed on one tenant vanished.** Early on, a migration that succeeded on 3 of 4 schemas was recorded as applied — and the 4th schema silently stayed behind, drifting from the others. That's what motivated the all-or-nothing recording rule above.

## Security

- Two isolated auth systems (platform vs. tenant), so no token class can cross into the other's routes.
- Tenant database credentials are encrypted at rest and decrypted only to build that tenant's connection.
- The AI service authenticates to the API with a shared secret and gets only purpose-built endpoints — it holds no database credentials at all.
- Customer free text is sanitized at capture and kept structurally separate from instructions anywhere it meets an LLM prompt.

## Testing

- **200+ tests in the core API repo**: the booking/reschedule engine, both auth systems, tenant isolation, and the internal AI-facing endpoints — run in CI on every push.
- **1,400+ deterministic tests across the platform**, plus a real-LLM eval suite (my partner's work) that scores live conversation journeys nightly in CI.

## Stack

| Layer | Tech |
|---|---|
| Core API | Python, FastAPI, SQLAlchemy 2.0 (async), MySQL, Redis, Pydantic v2 |
| AI service | Python, FastAPI, LangGraph, LangChain, Google Gemini, Redis, httpx |
| Web + admin | Next.js (App Router), React, TypeScript, SWR, Framer Motion |
| Messaging | WhatsApp Cloud API, approved message templates, interactive lists/buttons |
| Infra | GitHub Actions CI/CD, VPS + PM2 + nginx, Render, Vercel, Cloudinary |

## My role

The split, verified against the commit history of all four private repos (code walkthrough available on request; deploy-bot commits excluded):

| Service | My commits | Share |
|---|---|---|
| Core API | 197 of 267 | ~74% |
| Tenant web app | 203 of 254 | ~80% |
| Admin app | 46 of 47 | ~98% |
| AI service | 45 of 163 | ~28% |

- **Core API — led it.** The multi-tenant foundation (schema-per-business, pooled tenant connections, encrypted credentials, the cross-schema migration tool), both auth systems, the booking/reschedule engine and its business rules, storefront and dashboard endpoints, and reminder/notification scheduling.
- **Tenant web app — built it.** The public storefront (5 visual templates, online booking) and the staff dashboard (bookings, services, branches, staff, leave, settings), in Next.js.
- **Admin app — built it.** Platform-side onboarding and management of the businesses — all but one of the repo's commits.
- **AI service — contributed (45 commits).** The WhatsApp interactive UX layer (tappable service/branch/staff lists, clickable day-and-time pickers, the two-step time picker), deterministic reply-language detection so the bot always answers in the customer's language, anti-abuse and pricing guards in the booking flow, and the service's CI/CD deploy pipeline. The conversation architecture, Sinhala NLU, and eval suite are [my partner's work](https://github.com/methmal59/slotly-booking-platform).

## Code excerpts

Three self-contained excerpts, copied from production code I wrote:

- [`excerpts/tenant_database.py`](excerpts/tenant_database.py) — per-tenant engines, pooling, and encrypted credentials
- [`excerpts/atomic_reschedule.py`](excerpts/atomic_reschedule.py) — supersede-style reschedule with an approval-aware safety net
- [`excerpts/tenant_migrations.py`](excerpts/tenant_migrations.py) — applying one migration across N tenant schemas, recorded only on full success

## Screenshots

*(coming soon — storefront, dashboard, bot conversation)*

---

*Wasantha Bandara · [github.com/rmwpbandara](https://github.com/rmwpbandara) · rmwpbandara@gmail.com · [linkedin.com/in/rmwpbandara](https://linkedin.com/in/rmwpbandara)*
