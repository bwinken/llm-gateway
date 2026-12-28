"""The admin *Guide* page: for every setting an admin can change, what it
does, why it exists and what was traded for what.

The settings have grown past what a tooltip can carry, and the reason behind
a default is the first thing lost: this is where it is kept, next to the
panel that changes it. Pure data and look-ups: no database, no request.

Keep it true. An entry is added or changed in the same commit as the
setting it describes (``tests/test_admin_guide.py`` fails when an ``[app]``
key of the Limits tab has no entry, or a card links to an entry that is not
here). ``why`` and ``tradeoffs`` say what is in the rules /
``docs/architecture.md`` or what the owner decided, in plain words; they do
not guess. ``decided`` marks a choice the owner made, as opposed to one the
code forces.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Entry:
    id: str                     # anchor on the page: /admin/guide#<id>
    name: str
    what: str
    why: str
    tradeoffs: tuple[str, ...] = ()
    keys: tuple[str, ...] = ()  # where it is stored (config.toml key, column, file)
    default: str = ""
    decided: str = ""           # an owner's decision, in a line


@dataclass(frozen=True)
class Section:
    id: str
    title: str
    where: str                  # where in the panel it is changed
    href: str                   # link to that place
    intro: str
    entries: tuple[Entry, ...] = field(default_factory=tuple)


SECTIONS: tuple[Section, ...] = (
    Section(
        id="concurrency",
        title="Concurrency limit",
        where="Limits → Concurrency Limit",
        href="/admin#limits",
        intro=(
            "How many inference requests one account may have in flight at once. It exists because the "
            "on-prem GPUs are shared: one account running many agents in parallel fills the queue for everyone."
        ),
        entries=(
            Entry(
                id="concurrency-mode",
                name="Mode",
                keys=("[app].concurrency_limit_mode",),
                default="off",
                what="Off: nothing is counted. Monitor: over-limit requests are served and logged. Enforce: they get a 429 with Retry-After: 5.",
                why="Monitor lets you see who would be limited, and how often, before anyone is refused.",
                tradeoffs=(
                    "\"Unlimited\" is the mode Off, never a limit of 0: a limit is always a real number, so switching back on cannot come up with a missing one.",
                    "If the lease store cannot be reached, requests are served (it fails open). A database problem must not become an outage; the cost is that the limit does not hold during one.",
                    "Only chat, responses and messages are counted. Token counting, embeddings and rerank are light and are not.",
                ),
            ),
            Entry(
                id="concurrency-local",
                name="Local limit",
                keys=("[app].concurrency_limit",),
                default="8",
                what="In-flight requests to on-prem models, per account.",
                why="This is the limit that protects the shared GPUs.",
                tradeoffs=(
                    "Lower is fairer between accounts and slower for one person running many agents; higher is the reverse.",
                    "A cloud model served on-prem because the cloud budget is spent counts here: it loads the GPUs.",
                ),
            ),
            Entry(
                id="concurrency-cloud",
                name="Cloud limit",
                keys=("[app].concurrency_cloud_limit",),
                default="10",
                what="In-flight requests to Azure / AWS models, per account, counted apart from local ones.",
                why="A cloud backend has no shared-GPU contention, so it gets its own, wider limit. A full local count neither borrows from nor blocks the cloud one.",
                tradeoffs=(
                    "It still exists: without it one account could open any number of paid cloud requests at once.",
                    "A request moved to the cloud by peak overflow counts here, not as local.",
                ),
            ),
            Entry(
                id="concurrency-offpeak",
                name="Off-peak hours",
                keys=("[app].concurrency_offpeak_start", "[app].concurrency_offpeak_end", "[app].concurrency_offpeak_weekends"),
                default="none",
                what="During these hours (Asia/Taipei) local requests are not held to the local limit.",
                why="At night and on weekends the GPUs are idle; holding batch work to the daytime limit wastes them.",
                tradeoffs=(
                    "Local requests still take their slot off-peak, they are only never refused: the count is then true the minute the window closes.",
                    "It lifts the local limit only. Cloud keeps its limit around the clock, because the reason (idle GPUs) does not apply there.",
                    "A broken setting keeps the limit rather than lifting it.",
                ),
            ),
            Entry(
                id="concurrency-waive",
                name="Waive (per account)",
                keys=("users.concurrency_waived",),
                default="people: limited · service accounts: waived",
                what="An account with Waive is never limited.",
                why="Batch jobs legitimately run many requests at once, so service accounts are created waived.",
                tradeoffs=(
                    "Nothing else exempts an account: being an admin does not (an API key carries no admin right).",
                    "Un-waive a service account to limit it; the Special access strip counts every account that differs from its kind's default.",
                ),
            ),
        ),
    ),
    Section(
        id="spending",
        title="Spending limits",
        where="Limits → Default Daily Limit, Cloud Daily Limit, Cloud Budget Fallback",
        href="/admin#limits",
        intro=(
            "Every account has a daily budget in USD, resetting at Asia/Taipei midnight. On-prem prices are "
            "notional (they make usage comparable); cloud prices are what the provider charges."
        ),
        entries=(
            Entry(
                id="default-daily-limit",
                name="Default daily limit",
                keys=("[app].default_daily_limit_usd", "users.daily_limit_usd"),
                default="$10",
                what="The daily budget a new account gets. Saving it also raises every account below it up to it.",
                why="A floor that can be raised for everyone in one step, without editing each account.",
                tradeoffs=(
                    "0 is a $0 budget (every request refused), never \"unlimited\". There is no unlimited: a forgotten account cannot spend without bound.",
                    "Accounts set to $0 are left alone when the floor is raised: they were blocked on purpose.",
                    "Accounts above the floor are never lowered by it.",
                ),
            ),
            Entry(
                id="cloud-daily-limit",
                name="Cloud daily limit",
                keys=("[app].cloud_daily_limit_usd", "users.cloud_daily_limit_usd"),
                default="none",
                what="A cap on Azure + AWS spend per day for accounts with cloud access. An account's own cloud cap (Users tab → Manage) overrides it.",
                why="Cloud spend is real money, so it gets a tighter bound inside the overall daily limit.",
                tradeoffs=(
                    "One cap for Azure and AWS together: the account splits it however it likes. Separate amounts per provider existed and were retired; they only added ways to be refused.",
                    "It sits inside the daily limit, not beside it: cloud spend counts toward both.",
                    "An empty Cloud $ on an account means \"follow this default\", not \"no cap\". 0 refuses cloud.",
                    "It only applies to accounts with Azure or AWS access. Peak overflow has its own budget for everyone else.",
                ),
            ),
            Entry(
                id="cloud-budget-fallback",
                name="Cloud budget fallback",
                keys=("[app].cloud_budget_fallback",),
                default="off",
                what="On: an account whose cloud cap is spent gets the on-prem model instead of a 429 (the response carries X-Budget-Fallback).",
                why="Off is the long-standing contract: you get the model you asked for, or an explicit budget error. Switching to \"you get a model\" is an operator's decision, made once here.",
                tradeoffs=(
                    "On keeps people working; the cost is that they silently get a different model's output unless their client shows the header.",
                    "It applies to /v1/* only. /azure/v1/* and /aws/v1/* name their backend in the URL and never fall back.",
                    "The overall daily limit still applies: once that is gone, the request is refused either way.",
                ),
            ),
        ),
    ),
    Section(
        id="overflow",
        title="Cloud overflow",
        where="Limits → Cloud Overflow",
        href="/admin#limits",
        intro=(
            "The opposite direction of the budget fallback: while an on-prem server is congested, some accounts' "
            "requests for its models are served by a cloud model, within a daily budget. Added in November 2026 "
            "because the on-prem queue was full at peak hours while most people could, by policy, use the cloud."
        ),
        entries=(
            Entry(
                id="overflow-unit",
                name="Why whole accounts, never single requests",
                what="The gateway moves an account to the cloud and all its requests for that server follow, until it is moved back.",
                why=(
                    "Prompt caching. A conversation that alternated between an on-prem and a cloud model would pay the "
                    "full, uncached price on the cloud every turn, and a full prefill on-prem every time it came back, "
                    "which is exactly the load overflow is meant to remove."
                ),
                tradeoffs=(
                    "An account is moved per server: if server A is congested it keeps using server B on-prem. That costs a little bookkeeping and saves cloud money and data leaving the premises for nothing.",
                    "Moving the busiest accounts first relieves the queue fastest; it also sends the largest contexts, and the largest bills, to the cloud.",
                    "A model the gateway does not have (Claude Code subagents name several) is served by its on-prem stand-in, so it overflows with that server.",
                ),
                decided="Chosen over routing by request, by a hash of the account, and by a fixed 10-minute sentence.",
            ),
            Entry(
                id="overflow-mode",
                name="Mode",
                keys=("[app].overflow_mode",),
                default="off",
                what="Off: nobody is moved. Monitor: the job records who it would move and moves nobody. On: moved accounts are served by the cloud.",
                why="Like the concurrency limit and the IP allowlist, it can be watched before it acts.",
                tradeoffs=(
                    "In Monitor nothing relieves the queue, so the list keeps growing while it is congested: read it as \"who would have been first\", not as the size overflow would reach.",
                    "A Monitor list is never carried into On: switching modes moves everyone back and starts again.",
                    "Off moves everyone back at once.",
                ),
                decided="Went straight to On rather than a monitor period first: the queue was already full, and the budget bounds the cost.",
            ),
            Entry(
                id="overflow-budget",
                name="Daily budget",
                keys=("[app].overflow_daily_budget_usd",),
                default="$100",
                what="What overflow may spend on the cloud per day (Asia/Taipei), all accounts together. Once spent, everyone is moved back until midnight.",
                why="Overflow sends requests to a paid backend without anyone choosing to; a pool bounds what that can cost in a day.",
                tradeoffs=(
                    "It has a default, so switching the mode on starts spending up to $100 a day without a second step. The mode itself is off by default; that is the guard.",
                    "$0 moves nobody. A value in config.toml that is not a number counts as $0, not as the default.",
                    "The spend is summed by the job once a round, not per request, so it can overshoot by one round's worth.",
                    "When it runs out at the worst hour, the queue is full again. Too small a budget buys little; watch the card for a few days.",
                ),
                decided="A site-wide pool, shown on the card, on top of each account's own daily limit. The owner set its default to $100 a day.",
            ),
            Entry(
                id="overflow-stop",
                name="Stop at %",
                keys=("[app].overflow_budget_stop_pct",),
                default="85",
                what="At this share of the budget no further account is moved. Those on the cloud stay until they are moved back.",
                why="Without it, the moment the budget ran out everyone would return on-prem together, each with a cold prompt cache.",
                tradeoffs=("Lower drains the list more gently and leaves more of the budget unused; 100 uses all of it and ends abruptly.",),
            ),
            Entry(
                id="overflow-thresholds",
                name="Move at ≥ / Back at ≤",
                keys=("[app].overflow_waiting_high", "[app].overflow_waiting_low", "overflow_waiting_high / _low on a model"),
                default="12 / 2",
                what="Waiting requests on a server at or above which accounts are moved to the cloud, and at or below which they are moved back. Between the two nothing moves.",
                why="With one threshold the queue would drop below it right after a move, accounts would be released, it would rise again: endless back and forth, each crossing costing a cold cache.",
                tradeoffs=(
                    "A wider gap is steadier and keeps accounts on the cloud (and paying) longer; a narrow one reacts faster and flips more.",
                    "Servers differ in size, so a model can set its own pair in Models; the pair here is for the rest.",
                    "The number is vLLM's own waiting queue, read every 30 s. It is a snapshot, not an average.",
                ),
            ),
            Entry(
                id="overflow-consecutive",
                name="In a row",
                keys=("[app].overflow_consecutive",),
                default="2",
                what="How many readings in a row must be over (or under) before anyone is moved.",
                why="A burst of subagent calls can fill the queue for a moment. One reading is noise.",
                tradeoffs=("Higher ignores more noise and reacts later: each reading is a round of the job (about 30 s).",),
            ),
            Entry(
                id="overflow-pace",
                name="Move per round / Back per round",
                keys=("[app].overflow_grab_max", "[app].overflow_release_per_round"),
                default="2 / 1",
                what="Accounts moved to the cloud per round at most (one just over the threshold, this many at twice it), and accounts moved back per round.",
                why="In fast, out slow. A moved account's requests already on the GPUs still finish there, so the queue reacts late: moving many at once overshoots. Returning many at once fills the queue again.",
                tradeoffs=(
                    "Moving one at a time would take ten minutes to move twenty people while the queue keeps growing.",
                    "A larger number empties the queue sooner and spends the budget sooner.",
                ),
                decided="Both are settings, by the owner's wish; the scaling between one and the maximum is fixed.",
            ),
            Entry(
                id="overflow-stay",
                name="Min stay",
                keys=("[app].overflow_min_stay_min",),
                default="10 minutes",
                what="An account stays on the cloud at least this long, however short the queue gets.",
                why="It is a minimum, not a sentence: a fixed 10 minutes would return an account to a still-full queue and move it again, twice a cold cache every 10 minutes.",
                tradeoffs=("Longer means fewer crossings and more cloud spend after the peak has passed.",),
            ),
            Entry(
                id="overflow-idle",
                name="Idle after",
                keys=("[app].overflow_idle_min",),
                default="5 minutes",
                what="An account with no finished request for this long is idle, and is moved back first.",
                why="After a few quiet minutes neither side holds a warm cache for it any more, so moving it costs nothing. Among the rest, the longest on the cloud goes first.",
                tradeoffs=(
                    "Not a stack (last in, first out): the first people moved would spend the whole peak on the cloud, on their own budget.",
                    "Not purely first in, first out either: that would pull back someone in the middle of a conversation while an idle account sat on the cloud.",
                    "A long stream still running looks idle, because usage is recorded when a request finishes.",
                ),
            ),
            Entry(
                id="overflow-billing",
                name="Who pays",
                what="An overflowed request is billed at the cloud model's real price, counts toward the account's own daily limit, and is marked overflow on its dashboard and in /v1/usage.",
                why="So the books agree: one row, one price, in every report.",
                tradeoffs=(
                    "An account can reach its daily limit sooner because the gateway moved it: on-prem prices are notional, cloud prices are not.",
                    "An account with cloud access keeps its cloud cap. Once that is spent it is served on-prem rather than refused, since it asked for an on-prem model.",
                    "The anomaly scan may read a moved account's higher cost as a cost spike.",
                ),
                decided="The owner chose charging the account over charging only the pool.",
            ),
            Entry(
                id="overflow-who",
                name="Who may be moved",
                keys=("users.can_overflow_cloud",),
                default="allowed",
                what="Every person unless an admin turns Overflow off for the account (Users tab → Manage). Service accounts are never moved.",
                why="\"May this account's prompts leave the premises\" is a different question from \"may it pick a cloud model\" (Azure / AWS access), so it is a switch of its own.",
                tradeoffs=(
                    "Allowed by default means a new account in a restricted group can be moved until someone turns it off. The Special access strip lists every account that is off.",
                    "Turning it off moves the account back at once; a request already sent to the cloud finishes there.",
                    "Service accounts are left alone: moving the people frees enough, and nobody watches a program's requests go to the cloud.",
                ),
                decided="Default on, switchable at any time; service accounts untouched. Both the owner's.",
            ),
            Entry(
                id="overflow-failsafe",
                name="When something breaks",
                what="A stay is a lease the job renews every round. If the job stops, or a server's queue cannot be read, the stays lapse within 10 minutes. If the cloud refuses a moved request before answering, it is served on-prem.",
                why="Every failure ends on-prem: the data stays in, and the account still gets the model it asked for.",
                tradeoffs=(
                    "A request that is refused by the cloud and then served on-prem took the time of both attempts.",
                    "It keeps the cloud concurrency slot it was admitted with.",
                ),
            ),
        ),
    ),
    Section(
        id="accounts",
        title="Per-account switches",
        where="Users → Manage (an account's panel), or tick several rows",
        href="/admin#users",
        intro="What one account may do. Every switch that is not at its default is counted in the Special access strip above the tables.",
        entries=(
            Entry(
                id="account-cloud-access",
                name="Azure / AWS",
                keys=("users.can_use_azure", "users.can_use_bedrock"),
                default="off",
                what="The account may ask for that provider's models, and sees them in its model list.",
                why="Cloud models cost real money and send prompts outside, so access is granted per account.",
                tradeoffs=(
                    "An account without access that names a cloud model is not told \"forbidden\": it is served the on-prem stand-in. Cloud models are hidden through the model list, not through errors.",
                    "Revoking access also hides that provider's past spend from the account's dashboard.",
                ),
            ),
            Entry(
                id="account-disable",
                name="Disable",
                keys=("users.is_disabled",),
                default="off",
                what="The account's API key is refused and it cannot sign in.",
                why="Stops an account without losing its usage history, which deleting does not either: usage is the billing record and is always kept.",
                tradeoffs=("On the web pages an admin (by SSO scope) is let in even when their own account is disabled; on the API nobody is.",),
            ),
            Entry(
                id="account-sso-disabled",
                name="People whose sign-in was disabled (leavers)",
                keys=("OFFBOARDING_MODE (.env)", "users.sso_disabled_at"),
                default="off",
                what=(
                    "A job asks Keycloak, once an hour, which users are disabled there. In monitor mode a person "
                    "it reports is listed under Needs attention (and under the Users table's filter "
                    "\"Sign-in disabled, account still active\") until you disable the account; nothing is "
                    "disabled for you. In enforce mode the gateway disables the account itself and writes it to "
                    "the audit log as job:offboarding. The mode and the Keycloak client are set in .env "
                    "(OFFBOARDING_*), not on a page, and need a restart."
                ),
                why=(
                    "Disabling someone's sign-in does not stop their API key: the gateway checks a key against "
                    "its own accounts and never asks the identity provider. Without this, the key of a person "
                    "who left works until someone remembers to disable the account."
                ),
                tradeoffs=(
                    "Only an explicit \"disabled\" from Keycloak counts. A person Keycloak does not know, a failed "
                    "read or an empty answer marks nobody, so a wrong address or differing usernames cannot "
                    "disable anyone; the price is that a person who was deleted there instead of disabled is not found.",
                    "Keycloak says \"disabled\", not why: a suspended account looks the same as one of a person who left.",
                    "In enforce mode an account you enable again is disabled at the next check while Keycloak "
                    "still reports the person disabled. Who is employed is Keycloak's to say; make the exception there.",
                    "Enforce disables at most OFFBOARDING_MAX_PER_RUN accounts (20) in one check. With more due "
                    "it disables none and lists them for you: a list that long is more likely a mistake at the "
                    "source than a real day.",
                    "A service account is never touched. When its owner is disabled it is listed as an owner to review.",
                    "If the check itself stops working, Needs attention says so: a check that fails quietly "
                    "would look like a day on which nobody left.",
                ),
                decided=(
                    "Monitor first, enforce later: the owner chose to be told and to disable by hand until the "
                    "list has proven right. A person who comes back is enabled again by an admin, never by the "
                    "job. (2026-11)"
                ),
            ),
            Entry(
                id="account-unused-key",
                name="API keys nobody uses any more",
                keys=("UNUSED_KEY_MODE (.env)", "UNUSED_KEY_DAYS (.env)", "UNUSED_KEY_MAIL (.env)",
                      "users.api_key_replaced_at"),
                default="off",
                what=(
                    "A job looks once a day for the API keys of people that have not been used for "
                    "UNUSED_KEY_DAYS (90). In monitor mode they are listed under Needs attention (and under "
                    "the Users table's filter \"Unused key, due to be replaced\"); nothing is changed. In "
                    "enforce mode the gateway replaces the key itself: the old key stops working, the account "
                    "is otherwise untouched, and the person finds the new key on their dashboard, or gets it "
                    "when their terminal tool signs in again. Each replacement is in the audit log as "
                    "job:unused_keys. With UNUSED_KEY_MAIL=on the person is also told by mail, once, without "
                    "the key: what happened and where the new key is. The mode, the number of days and the "
                    "mail switch are set in .env, not on a page, and need a restart. Both the job and its mail "
                    "are off until switched on."
                ),
                why=(
                    "A key has no expiry, and a copy of it stays wherever it was once put: a settings file on "
                    "a laptop that was handed on, a script, a shell history. A key nobody uses is all risk "
                    "and no use; replacing it ends every copy at once."
                ),
                tradeoffs=(
                    "The key is replaced, the account is not disabled: a person who comes back after months "
                    "signs in and has a working key, with no admin involved. The price is that this does not "
                    "stop a person who left; that is the leaver check's job.",
                    "A person whose key was replaced meets a 401 from a client that still holds the old key. "
                    "Their dashboard says what happened, and the My API Key window offers the script that "
                    "puts the new key into Claude Code's settings. Without the mail that is the only way they "
                    "find out.",
                    "The mail is the one mail the gateway sends without an admin pressing a button: it is "
                    "about something the gateway did, so the switch is your word for all of them. It goes "
                    "through the mail job's batches like every other mail, is in the mail log as "
                    "key_replaced, needs mail to be configured, and is not sent for a replacement more than "
                    "7 days old (switching it on later does not mail old news).",
                    "A service account's key is never replaced, only listed: a program that runs once a "
                    "quarter would break, and nobody signs in as a service account to pick up a new key. "
                    "Regenerate one from its drawer once its owner has agreed.",
                    "Unused means the key's own last-use record. Because that record is written beside the "
                    "request and can fail quietly, an account with requests of its own key in the usage "
                    "record inside the period is never touched, and Needs attention says the two disagree.",
                    "At most UNUSED_KEY_MAX_PER_RUN keys (20) are replaced a day, the longest unused first. "
                    "Switching enforce on finds every key that was ever abandoned; the backlog is worked "
                    "through over the following days instead of all at once.",
                    "A key the gateway issued this way is not replaced again until someone has used it: "
                    "there is no old copy of it anywhere.",
                    "Fewer than 30 days is refused (the default is used): it would replace the keys of "
                    "people on leave.",
                ),
                decided=(
                    "Replace the key rather than disable the account, 90 days, service accounts left out and "
                    "only listed, and both the job and its mail off until switched on: the owner's choices. "
                    "A forced expiry of every key was decided against earlier. (2026-12)"
                ),
            ),
            Entry(
                id="account-department-sync",
                name="A person's department, kept current from Keycloak",
                keys=("OFFBOARDING_KEYCLOAK_ORG_ATTR (.env)", "users.org_code"),
                default="not set",
                what=(
                    "With the name of the Keycloak user attribute that holds the org code, the hourly check of "
                    "Keycloak also writes the department of a person whose department here differs, as their "
                    "next sign-in would, and records it in the audit log as job:offboarding. It does so in "
                    "monitor and in enforce: the mode is about disabling accounts."
                ),
                why=(
                    "A person's department is otherwise what their last sign-in said. Someone who moved and does "
                    "not open the web pages keeps the old one, and with it that department's IP allowlist rules "
                    "and the service accounts that belong to it."
                ),
                tradeoffs=(
                    "The attribute must hold the same code a sign-in gives. An empty value never overwrites a "
                    "department and a difference in upper or lower case only is not a change, so the two "
                    "sources cannot keep overwriting each other over spelling.",
                    "More than OFFBOARDING_MAX_PER_RUN (20) people to move in one check changes nobody and "
                    "Needs attention says so. A wrong attribute would rewrite everyone's org code, and an "
                    "enforcing IP allowlist admits by org code. For a real reorganisation, raise the number for one run.",
                    "With it set, the check lists every user of the realm each hour, not only the disabled ones.",
                    "A service account's department is the one you set, never Keycloak's.",
                ),
                decided="The owner asked for people who changed department to be found and updated by the same check. (2026-11)",
            ),
            Entry(
                id="account-owner",
                name="Owners of a service account",
                keys=("app_owners",),
                what="The people who see the service account's key and usage on their dashboard.",
                why="A program has no dashboard of its own; someone must be able to rotate its key.",
                tradeoffs=("Only a service account has owners, and an owner is an existing person: assigning a person's account would hand that person's key to someone else.",),
            ),
            Entry(
                id="account-department",
                name="Department of a service account",
                keys=("users.org_code", "app_owners"),
                default="none",
                what=(
                    "The department a service account belongs to, as an org code people sign in with. Its owners "
                    "see the account on their dashboard (its key, its usage, who it was used for) only while "
                    "their own department is that one. An owner who is in another department is told the account "
                    "is not shown and why, cannot regenerate its key, and is listed under Needs attention as an "
                    "owner to review, as is an owner whose account is disabled. Nothing is removed: the owner "
                    "stays assigned until you remove them, and sees the account again if their department matches again."
                ),
                why=(
                    "People change departments and leave. An owner sees the account's API key and who uses the "
                    "application, so that should end when they are no longer part of the team it belongs to, "
                    "without waiting for someone to remember the assignment."
                ),
                tradeoffs=(
                    "A person's department is what their last sign-in said, unless the check of Keycloak reads departments (see the entry above): someone who moved is otherwise noticed when they next sign in, and someone who left never signs in again, so the gateway only knows once their account is disabled or deleted.",
                    "Hiding the account does not take back a key the owner already copied. When an owner is listed for review, regenerate the key if they should no longer have it.",
                    "The code must be one at least one person has, compared without regard to case: a typing mistake would hide the account from every owner. A new owner must be in the department; one assigned earlier is never dropped by an edit.",
                    "With no department the owners are not checked, as before this setting existed.",
                    "The IP allowlist does not read it: a rule for a department admits that department's people, and a service account is admitted by its name or by a rule for everyone.",
                ),
                decided=(
                    "An owner must belong to the service account's department to see it, and an admin is warned "
                    "when one no longer does."
                ),
            ),
            Entry(
                id="account-description",
                name="Description of a service account",
                keys=("users.description",),
                default="empty",
                what=(
                    "One line saying what the account is, such as \"HR chat page\". It is shown beside the "
                    "account's name on its owners' dashboards and on the dashboard of every person it sent requests "
                    "for (X-On-Behalf-Of): under Spent today and in the Usage Flow card."
                ),
                why=(
                    "A person who finds part of their spend came \"through svc-hr-01\" has only a name to go by. "
                    "The description tells them which application that is."
                ),
                tradeoffs=(
                    "Everyone the account sends requests for can read it: write nothing there that only its owners should know.",
                    "It is text for people. Nothing routes, limits or bills by it, and a person's account has none (a person is named by their sign-in).",
                ),
            ),
            Entry(
                id="account-acts-for-users",
                name="On behalf of a user (X-On-Behalf-Of, from any service account)",
                keys=("usage_logs.via_user_id",),
                default="always available; each request decides",
                what=(
                    "Each request of a service account decides whose it is. With the header X-On-Behalf-Of: <username> "
                    "it is that person's: their daily limit and cloud cap, their cloud access, their "
                    "bill and their dashboard. The service account is recorded as the way it came in. The application "
                    "may also label a request with entries of its own (X-Gateway-Tags: module=invoice-ocr,ticket=4821); "
                    "those are recorded in Langfuse with the request, so it can be looked up later, and go no further. A request "
                    "without the header is the service account's own: its daily limit, its access, its bill. One that names "
                    "someone who has no account here, a disabled account or a service account is refused, and so is an "
                    "empty header: a request meant for a person never lands on the service account's bill instead."
                ),
                why=(
                    "So that an application shared by many people does not hide who is using it: usage is known and "
                    "charged per person, and one heavy user cannot spend the budget of everyone else on it."
                ),
                tradeoffs=(
                    "The name is the application's word, not proof. The gateway authenticates the application (its key); the application authenticated the person. It is enough to know and charge who used it, not to prove it against someone who denies it.",
                    "Whoever holds a service account's key, any service account's, can spend any person's daily budget. Keep the key on the application's server only, and give the account an IP allowlist rule for that server.",
                    "The gateway cannot tell a forgotten header from a request of the account's own: both are billed to the service account. Its own daily limit is what bounds that, so set it to what the application itself should spend.",
                    "The application cannot give a person more than they have: a cloud model is served only to a user with that cloud access, and a user over their limit gets the usual 429.",
                    "The header is honoured from a service account, and from nobody else. A person's key that sends it is served as that person.",
                    "The key, its last use and the IP allowlist stay the application's; the concurrency limit counts on the person, together with what they send themselves.",
                    "The service account's own daily limit, cloud cap, Azure / AWS access and concurrency waiver apply to its own requests only. There is no total cap on what an application sends for its users: what bounds that is each user's own limit.",
                    "The header is for model requests only. On behalf of a user the application sends requests and reads the model list (/v1/models). It cannot read anything about the user's account: /v1/me, /v1/status, usage history, notices and settings answer 403 with the header, and without it they answer about the service account itself.",
                    "The model list it gets is the named user's own: the models that user would see with their own key. Which models are listed at all is one tick per model for everyone, Listed in GET /v1/models on the Models page; there is no list per application.",
                    "Client rules ignore these requests: what they show is the application's setup, not the person's client.",
                ),
                decided=(
                    "Any service account may name a user, with no switch to turn on first, and a request that names "
                    "nobody is charged to the service account. "
                    "Usage sent for a user is charged to the user, not to the service account. A user "
                    "who has no account on the gateway is refused, never created on the application's word. "
                    "An application cannot read a user's budget or status: the header only says whose model "
                    "request this is."
                ),
            ),
        ),
    ),
    Section(
        id="models",
        title="Per-model settings",
        where="Models (the model editor)",
        href="/admin/models",
        intro="Routing choices made per model. Saved to config.toml and picked up by every worker without a restart.",
        entries=(
            Entry(
                id="model-overflow-to",
                name="When congested, overflow to",
                keys=("overflow_to", "overflow_waiting_high", "overflow_waiting_low"),
                default="nothing",
                what="The Azure / AWS model that serves this on-prem model for moved accounts, and optionally this server's own thresholds.",
                why="Only a person can say which cloud model is a fair stand-in for which on-prem one, so the gateway never guesses: no value, no overflow.",
                tradeoffs=(
                    "Keep the mapping fixed: a conversation's cloud prompt cache depends on always landing on the same model.",
                    "For Claude Code on AWS pick a Claude entry with native Messages; the Converse path does not carry prompt caching.",
                    "A pricier stand-in spends the budget and the accounts' limits faster.",
                ),
            ),
            Entry(
                id="model-rate-limit-fallback",
                name="When rate limited (429), retry on",
                keys=("rate_limit_fallback",),
                default="nothing",
                what="Another model of the same provider that takes the request when this one answers 429, up to three hops.",
                why="Provider quotas are per deployment; a second deployment often has room.",
                tradeoffs=(
                    "Same provider only: a 429 never moves a request between Azure and AWS, or onto the GPUs.",
                    "It switches only before the client has received anything.",
                ),
            ),
            Entry(
                id="model-fallback",
                name="Fallback when a server is down",
                keys=("[fallback].<type>",),
                default="the first server of that type that is up",
                what="The on-prem model that serves a request whose own model is down or not configured.",
                why="An unknown name falls back rather than failing: clients are often configured with a model the gateway does not have.",
                tradeoffs=(
                    "Forgiving, and it hides typos: the Clients tab's check CC004 tells the account instead.",
                    "Every such request lands on this one model. If that is your largest, small jobs sent under unknown names fill it.",
                ),
            ),
            Entry(
                id="model-list-in-api",
                name="Listed in GET /v1/models",
                keys=("list_in_api",),
                default="listed",
                what=(
                    "Ticked, the model is in the list a client asks the gateway for: GET /v1/models and /models, and "
                    "the Azure and AWS listings. That is what fills the model picker of Claude Code and of an "
                    "application. Unticked, it is left out for everyone and every key; a request that names it is still served."
                ),
                why="For models kept for a few programs, or being phased out, without advertising them to every model picker.",
                tradeoffs=(
                    "It is one list for everyone. An application that sends requests for its users gets each user's own list; there is no list per application or per account.",
                    "Unlisted is not private: anyone who knows the name can use it.",
                    "It is apart from the dashboard tick: a model can be offered to clients and kept off the dashboard, or the other way round.",
                    "A model that has no setting of its own follows the dashboard tick, as every model did when one tick did both.",
                ),
                decided="What clients are offered and what the pages show are two separate settings, each with its own tick.",
            ),
            Entry(
                id="model-hidden",
                name="Shown on the dashboard",
                keys=("hidden",),
                default="shown",
                what=(
                    "Ticked, the model is in the model tables people see on the dashboard, and in GET /v1/status, "
                    "the same tables by API key. Unticked, it is left out there; a request that names it is still served."
                ),
                why="The dashboard is what people read to choose a model; a staged or retiring one need not be there.",
                tradeoffs=(
                    "It does not change what GET /v1/models lists: that is the tick above.",
                    "A model taken off the dashboard is also never named there as the stand-in for a model that is down.",
                ),
            ),
        ),
    ),
    Section(
        id="security",
        title="Security switches",
        where="Security → IP Allowlist, Guardrails, Auto mode review",
        href="/admin#security",
        intro="Each can be watched before it refuses anything. The allowlist fails in the direction that keeps the service up; Guardrails lets the admin choose, scope by scope.",
        entries=(
            Entry(
                id="ip-allowlist-mode",
                name="IP allowlist mode",
                keys=("[app].ip_allowlist_mode",),
                default="off",
                what="Off, Monitor (requests from outside the rules are logged and served) or Enforce (they get 403). A rule is an address range, who it admits, and an optional window.",
                why="An API key that leaks is useless from an address no rule covers.",
                tradeoffs=(
                    "Only API requests are checked. The admin pages stay reachable from any address, or a wrong rule could lock out the person who has to fix it.",
                    "Only admins add or end rules; accounts cannot open access for themselves and are not shown their address.",
                    "Rules name usernames and org codes, not account ids, so deleting an account never changes a rule.",
                ),
            ),
            Entry(
                id="tool-review",
                name="Auto mode review",
                keys=("[app].tool_review_mode", "[app].tool_review_model", "[app].tool_review_instructions"),
                default="off · no model · the built-in instructions",
                what="Claude Code's auto mode sends each shell command and web fetch to the gateway before it runs, through a hook in the user's settings (once the review is On, the dashboard asks everyone who uses Claude Code to add it and has the script), and an on-prem model answers: allow, ask the person, or deny. Off; Monitor (the verdicts are logged and Claude Code goes on as without the hook); or On.",
                why="Auto mode's own check runs on Anthropic's server, only for Claude models, and from 2027-02-16 Claude Code no longer runs it itself. Without a check of the site's own, auto mode on an on-prem model asks about every action.",
                tradeoffs=(
                    "The model decides what runs unattended on people's machines. A weak one allows what it should not: try your own commands on the card, and look at Monitor, before On.",
                    "It is not shown the conversation, so it judges what an action does and not whether the person asked for it.",
                    "The built-in instructions allow ordinary work, a plain git push included, and stop only what is dangerous. A forced push, publishing, deploying, wiping a whole folder tree, sudo, ssh and running a download are always asked about; the model is not consulted. These rules read the command's text, so they are a safety net and not a wall.",
                    "No readable answer allows nothing: the person is asked, and where nobody can be asked (claude -p) the action does not run.",
                    "Each user runs the script once per machine. The card counts the people whose hook has called; it sees the account and not the machine, so a second machine without it goes unnoticed. Switched Off while people still have the hook, it answers each of their commands with a 404: use Monitor instead.",
                    "With Langfuse configured each verdict is recorded there by account, tool and decision. The command and the reason go with it only while LANGFUSE_CAPTURE_IO is on: a command can carry a password.",
                ),
                decided="The owner chose an on-prem model of the gateway as the judge, picked in the admin panel (2026-12-22).",
            ),
            Entry(
                id="guardrails",
                name="Guardrails: the judge, its two groups and four scopes",
                keys=("[guardrails].enabled", "[guardrails.dlp.<scope>].mode", "[guardrails.conduct.<scope>].mode", "[guardrails.<group>.<scope>].policy", "[guardrails.categories]"),
                default="off · both groups Off in every scope",
                what="A general LLM or VLM reads the newest turn of a request (text, tool results and, for a VLM, images) before it is sent, and the model's answer (text and tool calls) before the client gets it, and judges them by the policies and the categories written on the card. Input and output, cloud and on-prem, are four scopes. In each, two groups are set separately: DLP (the data) and Conduct (the behaviour), each with its own mode (Off, Monitor, Block), policy and categories with a rule per scope.",
                why="What may not leave the company is a different list from what may not reach an on-prem model, and what a model may tell a client to run is a third. A policy in words covers what a pattern cannot: a contract, a design, a command that sends a file out.",
                tradeoffs=(
                    "The judge is a model: it misjudges, and under Block every judged request waits for it, once for its input and once for its answer. Monitor adds no latency and shows what Block would refuse.",
                    "Tool results are where a file's content arrives in an agent's loop; judging them is a judge call for every step of the loop.",
                    "The judge sees what it judges, so it has to be a model inside the company.",
                    "Peak overflow asks the cloud scope before it moves a request: one that scope refuses is served on-prem instead of being refused.",
                    "Only the newest turn is judged. A conversation that began on an on-prem model and moves to a cloud one takes its earlier turns with it, unjudged by the cloud scope.",
                ),
                decided="The owner chose a general LLM / VLM as the judge, rather than patterns or a fixed guard model, for input and output and for cloud as well as on-prem traffic, with the policy and the rules edited here (2026-12-14).",
            ),
            Entry(
                id="guardrails-groups",
                name="Guardrails: DLP and Conduct, two groups in one judge call",
                keys=("[guardrails.dlp]", "[guardrails.conduct]", "[guardrails.categories.<name>].group", "[guardrails.categories.<name>].user_message", "[guardrails.<group>].block_message"),
                default="every category in its built-in group · both groups Off",
                what="Two policy groups. DLP is about the data: what the content holds and where it would go (secrets, personal data, confidential material, data sent out). Conduct is about the behaviour: what is being asked for, or what an answer or a tool call would do (a jailbreak, a harmful request, a destructive command). A category belongs to one group. Each group has, in each scope, its own mode, failure handling and policy text, and its own refusal message. Where both are on in a scope, one request to the judge carries both policies; the gateway then applies each group's rules to that group's categories.",
                why="The two are owned and tuned differently: a site may refuse confidential data on its way to a cloud model on day one and only watch how people use the service for months. Set separately, one can block while the other monitors. Asked together, a request waits for one verdict, not two, and the judge's load does not double.",
                tradeoffs=(
                    "One call means one wait and one failure: where either group is in Block, the request waits for the judge, and where either group fails closed, a judge that does not answer refuses the request for both.",
                    "The judge reads both policies at once. A long policy in one group makes every check longer for the other, and a category that could belong to either should be given to one.",
                    "A violation the judge files under no listed category cannot be told apart: it counts in full for every group that is on in that scope.",
                    "Conduct judges what the user asks for: text a tool returned is material, not the user's request, unless the Conduct policy says otherwise. Whether tool results are read at all is the scope's own setting, shared by both groups.",
                    "When both groups block, the client gets both messages, DLP's first. The weekly report, the Langfuse score guardrails_group and the daily finding count each group on its own.",
                    "A refusal names the categories found, so the user knows which policy they broke. A category's name is shown as it is; the optional sentence beside it ([guardrails.categories.<name>].user_message, the second box of its row) follows the name. What the judge looks for (the description) is never shown: it would say how to get past the check. Write the sentence about the rule, not about how it is detected.",
                ),
                decided="The owner asked for Guardrails to cover user behaviour beside data loss, in one judge request and set separately, and named the second group Conduct (2026-12-14).",
            ),
            Entry(
                id="guardrails-judge-request",
                name="Guardrails: how the judge is asked (thinking, structured output)",
                keys=("[guardrails].thinking", "[guardrails].structured_output", "[guardrails.request_extra]"),
                default="thinking off · structured output on",
                what="Two switches on the judge's request. Thinking off: the request carries chat_template_kwargs.enable_thinking = false, so a model that can skip its thinking pass does. Structured output on: the reply's JSON schema is sent as response_format, with the scope's category names as the only ones allowed, so the judge's server produces nothing but a verdict the gateway reads.",
                why="A verdict is a yes or no with a category. Under Block every judged request waits for it, and a stream judged as it comes waits at every tool call and at its end, so the judge's answer time is latency the user feels. A reply that is not the expected JSON is no verdict at all (parse_error), which a scope failing closed turns into a refusal.",
                tradeoffs=(
                    "Without thinking, a hard case (a long policy, content that only looks like a secret) is judged less carefully. Tick thinking for such a policy and raise Judge max tokens and the timeout; the reason the judge gives is then written after it has thought.",
                    "enable_thinking is the Qwen3-style switch: a model whose template does not know it thinks or not as it always does, and one that cannot stop thinking still works (its thinking is skipped when the reply is read).",
                    "A model that thinks all the same spends Judge max tokens on its thinking first: a reply cut there has no verdict (parse_error), and Try a text says the model was still thinking. Either turn its thinking off with its server's own switch in Extra request fields, or leave room for it: a larger Judge max tokens and timeout, which every judged request then waits for under Block.",
                    "Structured output needs a server that implements response_format with a JSON schema (vLLM does). One that refuses a field of the two is asked again without that one and remembered, so nothing breaks; Try a text says which was refused.",
                    "When the judge's server refuses a request (HTTP 400), Try a text shows what the server itself said: which field it does not know, or which value of an Extra request field it does not take. Only that page shows it, since a server's error may repeat the text it was sent. It also asks the server afresh each time, so a server that takes the fields after an upgrade is sent them again.",
                    "The schema keeps the reply's shape, not its judgement: a verdict can be well-formed and wrong.",
                    "Extra request fields are for what the two switches do not cover (a reasoning effort, a sampling field); a field set there wins over what the gateway adds.",
                ),
                decided="The owner raised both on 2026-12-14 (thinking off by default, a structured reply); they have been the defaults since.",
            ),
            Entry(
                id="guardrails-on-failure",
                name="Guardrails: when the judge gives no verdict",
                keys=("[guardrails.dlp.<scope>].on_failure", "[guardrails.conduct.<scope>].on_failure"),
                default="open",
                what="Per group and scope, what Block does when the judge times out, errors or answers something the gateway cannot read. Fail open serves the request unjudged and records the failure; fail closed refuses it with a 503. A reply counts only when it is the verdict asked for: the gateway never takes a yes or a no from prose, and it does not ask the judge again.",
                why="For data that must not leave, an unjudged request is the leak the scope exists to stop; for everything else, a judge that is down should not take the service down with it. Which one a scope is, is the site's call.",
                tradeoffs=(
                    "Fail closed makes the judge a dependency of that traffic: while it is down or slow, every request of the scope is refused. Status → Outside services shows it.",
                    "The judge call is one for both groups, so a scope fails closed as soon as one group in Block there does: a group that fails open cannot let through what the other refuses.",
                    "Monitor never refuses, so it has nothing to fail closed.",
                    "A reply that cannot be read is recorded with its cause (cut at Judge max tokens, empty, not the JSON asked for), never with its text, which may repeat what was judged. Try a text on the card shows how such a reply began. Asking again would give the same reply at temperature 0 and double the wait; structured output and thinking off are what keep replies readable.",
                ),
                decided="The owner asked for the choice per scope (2026-12-14); it has been per group since the two groups were set separately.",
            ),
            Entry(
                id="guardrails-context",
                name="Guardrails: how much the judge reads (Max chars, Judge max tokens)",
                keys=("[guardrails].max_chars", "[guardrails].max_tokens"),
                default="12000 characters · 512 tokens",
                what="One check is one request to the judge: its system prompt (the instructions, the policy and the categories of each group that is on in the scope, and the reply format), one message holding what is judged, and the images. Max chars (500 to 200,000) is the most text that message carries: longer content keeps its first half and its last half, with a line of dots between, and the middle is not judged. Judge max tokens (64 to 8,192) is the most the judge may answer.",
                why="A check has to fit the judge model's context and come back in time, whatever a request holds: a pasted file, a tool result of a megabyte, an answer of many pages. What matters is most often at the start (what the turn asks, the top of a file) or at the end (the newest tool result, the command an answer ends with), so those are what is kept.",
                tradeoffs=(
                    "The limit is in characters, not tokens: the gateway does not know the judge's tokenizer or its context length. As a rule of thumb a character is a third of a token for mixed text and up to one for Chinese, and an image is a thousand tokens or more. Content the judge's server refuses as too long is no verdict, which the scope's failure handling decides.",
                    "What is cut from the middle is not judged and the verdict does not say so: a secret in the middle of a long paste passes. Raise Max chars if the judge has the context for it; every check then takes longer.",
                    "Only the newest turn is sent, never the system prompt or earlier turns, so a long conversation costs no more than a short one.",
                    "A stream judged as it comes sends everything so far at every check: its checks grow until they reach Max chars and stay there, keeping the answer's start and its newest part.",
                    "A reply cut at Judge max tokens is read only when its verdict was already written (the reason is what gets cut); cut earlier, for instance inside the thinking of a judge that thinks, it is no verdict. Raise it with thinking on.",
                ),
            ),
            Entry(
                id="guardrails-streams",
                name="Guardrails: streamed answers",
                keys=("[guardrails].output_cloud.stream", "[guardrails].output_cloud.stream_every", "[guardrails].output_local.stream", "[guardrails].output_local.stream_every"),
                default="live · every 40 chunks",
                what="What an output scope under Block does with a streamed answer. Judge as it comes (live): the client gets the stream as it comes; after every N chunks the judge is shown the whole answer so far, and the first verdict that blocks cuts the stream there, with the refusal as its error event. Judge at the end (after): delivered whole and judged afterwards, never cut. Hold: the whole answer is kept back until the judge has seen it, then sent at once or refused.",
                why="A stream that has been sent cannot be taken back. Judging it while it is written stops it at the first piece the judge objects to and keeps it streaming; each call is given everything so far, because a secret or a command is rarely inside one chunk.",
                tradeoffs=(
                    "Judged as it comes, what was sent before the cut stays sent: up to N chunks, plus what arrived while the judge was answering. A smaller N cuts sooner and calls the judge more often; one call runs at a time, so a slow judge is simply asked less often, each time about everything that came meanwhile.",
                    "A tool call's last event and the end of the answer wait for a verdict on everything before them, so a client never has a complete tool call the judge has not seen. That wait is the judge's answer time, once per tool call and once at the end.",
                    "Every call is given the whole answer so far (cut to Max chars, head and tail), so a long answer is read many times: the judge's load grows with the answer's length divided by N.",
                    "An answer cut while the model is still writing is closed at once, like a stream the client abandoned: the model stops, the request is not billed, and it is recorded in Langfuse by Guardrails itself. One cut at its end (a tool call's last event, the end of the answer) had been generated in full and is billed as usual.",
                    "Judged at the end, a streamed answer is never refused: what the policy would block is recorded as a flag. An agent's tool call has reached the client by then.",
                    "Held, the client sees nothing until the model has finished and the judge has answered: the answer no longer streams, and a client with a short idle timeout may give up on a long one. A refused answer was still generated: its tokens are billed.",
                ),
                decided="The owner asked for a streamed answer to be judged every N chunks, each time with everything so far, and cut at once when the judge objects (2026-12-14). It is what Block does with a stream unless another choice is made.",
            ),
            Entry(
                id="guardrails-images",
                name="Guardrails: images in a request",
                keys=("[guardrails].vision", "[guardrails].max_images", "[guardrails].input_cloud.parts", "[guardrails].input_local.parts"),
                default="images ticked on both input scopes · judge not marked as a VLM · 4 images",
                what="The images of a request's newest turn, the user's own and those a tool returned (a screenshot, a scanned page), are shown to the judge beside the text when the judge is marked as a model that reads images and the input scope ticks Images. At most Max images are sent, the newest ones.",
                why="A screenshot of a contract or of a terminal holding a key leaves the company as surely as its text does, and a judge that reads only text never sees it.",
                tradeoffs=(
                    "It needs a judge that reads images: a text-only model refuses a request holding one, so nothing is sent to it. Until the VLM box is ticked, images pass unjudged.",
                    "What the judge was not shown is counted on the verdict (images_unjudged in Langfuse): images beyond the limit, images with a text-only judge, and a turn of images alone is recorded as skipped.",
                    "Images make every judge call slower and larger. Only images are read: a PDF or another file attached to a request is not.",
                    "Try a text on the card takes an image too, to see what the judge makes of one before turning a scope on.",
                ),
                decided="The owner asked for images in the input to be judged (2026-12-14).",
            ),
            Entry(
                id="guardrails-file",
                name="Guardrails: a settings file of its own",
                keys=("guardrails.toml", "guardrails.toml.example", "CONFIG_DIR (.env)"),
                default="no file · everything off",
                what="Everything on the Guardrails card is stored in guardrails.toml, beside config.toml, as one [guardrails] table. Save writes that file and nothing else; every worker reads it again when it changes, without a restart. Without the file everything is its default, which is off. guardrails.toml.example explains every key and is read by nobody.",
                why="The policies are long texts, written by other people than the models and the prices are set by. In a file of their own they are saved, backed up, compared and handed over by themselves, and a save of one never rewrites the other.",
                tradeoffs=(
                    "It is one more file to take along: back it up and move it with config.toml. It holds the judge's API key and the policies, so it is readable by the gateway's account only.",
                    "A [guardrails] section left in config.toml is not read. A site that had one moves it to guardrails.toml as it is.",
                    "A file edited by hand into something that does not parse changes nothing in a running gateway: the settings read before stay in force, the Status tab and this card say so, and Save is refused until the file is fixed or removed, so that it does not replace what someone was editing. A worker that starts with such a file has the defaults.",
                ),
                decided="The owner chose a file of its own for Guardrails' settings, apart from config.toml (2026-12-14).",
            ),
        ),
    ),
    Section(
        id="status",
        title="Status tab",
        where="Status",
        href="/admin#status",
        intro=(
            "Everything the gateway depends on, and whether each looks right: the on-prem servers, the cloud "
            "backends, the database, the background jobs, the outside services and Keycloak. It changes nothing. "
            "The MCP gateway's own lights are on its panel (/admin/mcp)."
        ),
        entries=(
            Entry(
                id="status-tab",
                name="What a light on the Status tab can and cannot tell",
                keys=(
                    "STATUS_PROBE_INTERVAL_S (.env)", "status_probes", "scheduled_jobs", "usage_rollup_state",
                    "usage_logs (today)", "client_mail_log", ".env", "config.toml",
                ),
                default="checked every 5 minutes",
                what=(
                    "A row of lights, one per thing the gateway depends on: green is working, red is something "
                    "to look at, a ring is on but not seen working yet, grey is off. Hold the pointer over a light "
                    "for what it is and what is known of it; click it for its card underneath, which has the "
                    "details and where the proof from end to end is (a Test connection button, a test mail, a "
                    "script). A card with nothing to look at starts folded. The tab's badge counts the red lights."
                ),
                why=(
                    "What can break was spread over the startup log, the job records and each feature's own "
                    "card, and a downstream that stopped answering showed only as failed requests. Here it is in "
                    "one place, and what does not depend on the worker is also listed under Needs attention."
                ),
                tradeoffs=(
                    "Opening the page asks no service anything. The asking is a background job: every 5 minutes "
                    "(STATUS_PROBE_INTERVAL_S in .env, in seconds; 0 turns it off) one worker makes one read per "
                    "outside service and keeps the answer, which every worker then shows. So a light can be up to "
                    "5 minutes behind, and the tab says when the last check was.",
                    "What is asked is a read, nothing more. Keycloak: the realm's public signing keys, the same "
                    "read the token check makes, with no client, no secret, no sign-in and nothing about a user. "
                    "Langfuse: the project its key pair belongs to. Guardrails' judge: the list of models its "
                    "server serves. Azure: each endpoint's list of models, with its key. No model is called, so "
                    "nothing is billed, and nothing is written anywhere.",
                    "Not asked: AWS Bedrock (it has no read that costs nothing and needs no further permission) "
                    "and the mail server (the mail log is its evidence). Their lights go by what was really "
                    "served or sent, so one nothing has used yet is a ring, not green.",
                    "A light turns red only on a proven fault: the service was not reached, answered with a "
                    "server error, or refused the key. One failed read is tried again a second later before it "
                    "is believed. Any other answer counts as the service being there.",
                    "Green means the service answers a read, not that everything behind it works: Keycloak's "
                    "light does not see oauth2-proxy's own connection (where the browser sign-in happens) or "
                    "anyone's roles; Langfuse's does not prove that every record sent arrives; Azure's does not "
                    "prove a deployment or its quota. The scripts and buttons each row names prove those.",
                    "The on-prem servers' lights are this worker's own health check (every 30 seconds), and a "
                    "few rows still show what the worker that drew the page saw itself (its last request to a "
                    "backend, its last call to Guardrails' judge): reload to ask another worker.",
                    "Needs attention gets only what is the same on every worker: a service the status check "
                    "found not answering, a job that failed or stopped running, a rollup days behind, a schema "
                    "that does not match the code, mail failing several times in a row, a setting that cannot work.",
                    "A background job is called not running when it has not started for three times its "
                    "interval (and at least 15 minutes more than it): the job loops look for work about once a minute.",
                ),
                decided=(
                    "The owner asked for a row of lights with the explanation on hover, and that the check of "
                    "Keycloak be a health check only: it reads the public keys and never signs in."
                ),
            ),
            Entry(
                id="keycloak-connections",
                name="What the Keycloak connections card can and cannot tell",
                keys=(
                    "KEYCLOAK_* (.env)", "OFFBOARDING_KEYCLOAK_* (.env)", "API_KEYCLOAK_TOKEN_ENABLED (.env)",
                ),
                default="read-only",
                what=(
                    "One row per connection: the sign-in's token check (the realm's signing keys), the read-only "
                    "directory client (the leaver check reads Keycloak's users with it) "
                    "and API tokens on the model API. The on-behalf lookup asks the AD detector's API and has "
                    "its row beside the AD detector's, on the outside services card. The MCP gateway's own sign-in and "
                    "token exchange are on its panel (/admin/mcp), as a card of their own. A row says whether it is on, why it cannot work when it cannot, what was last seen "
                    "of it, and the script that proves it from end to end. Every setting behind it is in .env "
                    "and needs a restart."
                ),
                why=(
                    "A setting that asks for something which cannot work is one error line in the startup log, "
                    "and the gateway starts all the same; a connection that stops working later shows only as "
                    "refused requests. The card keeps both in sight, and a setting that cannot work as written "
                    "is also listed under Needs attention."
                ),
                tradeoffs=(
                    "Whether Keycloak answers is the background status check's one read of the realm's public "
                    "signing keys, every 5 minutes, with no credential. Everything else on the card is settings "
                    "and what the gateway has seen in use: the page reads no Admin API and signs in nowhere, so "
                    "the directory client says \"not used yet\" until "
                    "something used it, not \"working\".",
                    "What a worker has seen itself (its signing keys, its last token exchange) "
                    "is that worker's own, and the page is drawn by whichever worker answered: reload to ask "
                    "another. The leaver check's result is kept in the database and is the same on every worker.",
                    "It does not see oauth2-proxy's own connection to Keycloak, where the browser sign-in "
                    "happens, nor which roles a person holds. The preflight scripts check both, with a real token.",
                ),
            ),
        ),
    ),
    Section(
        id="mcp-gateway",
        title="MCP gateway panel",
        where="MCP gateway",
        href="/admin/mcp",
        intro=(
            "The MCP gateway (beta) has a panel of its own, /admin/mcp, beside the LLM gateway's /admin: its "
            "lights and cards, and the MCP servers registered behind it. Accounts, sign-in and the audit log "
            "are shared by the two gateways and stay on /admin."
        ),
        entries=(
            Entry(
                id="mcp-data-sources",
                name="MCP data sources: adding a server behind the MCP gateway",
                keys=("mcp_servers.toml (CONFIG_DIR)", "MCP_GATEWAY_ENABLED (.env)", "KEYCLOAK_CLIENT_SECRET (.env)",
                      "MCP_CA_FILE (.env)"),
                default="no file: no server",
                what=(
                    "The MCP gateway (beta) stands in front of the MCP servers of other applications. Which ones "
                    "is a file, mcp_servers.toml beside config.toml: one [servers.<id>] entry per server, with "
                    "its address (url) and the application's Keycloak client id (audience). The id is the prefix "
                    "of its tools (app-a__search_orders). A person finds and calls a server's tools only while "
                    "they hold a role of that Keycloak client (any role, or one of the entry's roles list). The "
                    "file is read again when it changes, without a restart; it is edited by hand or on the "
                    "MCP servers card. Both cards are on the admin's MCP gateway panel (/admin/mcp), a page of "
                    "its own beside the LLM gateway's /admin: MCP data sources shows what is registered, whether "
                    "each server answers, and the line a model is told about it."
                ),
                why=(
                    "A server is added one at a time and tried before people rely on it: register it switched "
                    "off, press Test on the MCP servers card (or run the MCP preflight script with --token FILE "
                    "--source <id>), which exchanges a real token and reads the server's tools without calling "
                    "any, then switch it on and see its light turn green."
                ),
                tradeoffs=(
                    "What a server is sent is a token Keycloak exchanged for that application and that person, "
                    "never the person's own token and never a key: the server decides what the person may see, "
                    "as it does for its own users. So KEYCLOAK_CLIENT_SECRET must be set, and the application's "
                    "roles must be in the gateway's token (docs/mcp-gateway/keycloak.md).",
                    "The gateway connects only to the addresses in this file. A file with a mistake in it is not "
                    "taken into use: the last good one stays, and the card says what is wrong.",
                    "The light is the background status check: one request without a token, of which only the "
                    "status is read. A server that asks for a token is one that is there. It does not prove that "
                    "the server accepts the exchanged token: the first search does, and the script.",
                    "A server's tools are read with the token of whoever searches, about every ten minutes a "
                    "worker, and kept for everyone who may use it: a server must list the same tools to everyone. "
                    "What a worker has seen of a server (its tools, its last call) is that worker's own.",
                    "A call is sent once. After a timeout it is not sent again (the tool may have run); a server "
                    "that fails five times in a row is left alone for 30 seconds, and the other sources go on.",
                    "A server must answer each request with one JSON body, hold no session, and have a "
                    "certificate the gateway trusts (MCP_CA_FILE names a company CA; without it the one given "
                    "for Keycloak is used). docs/mcp-gateway/downstream.md is the contract for its team.",
                    "Nothing of a call is kept but who called which tool and whether it worked, in the gateway's "
                    "log: never the arguments or the result.",
                ),
            ),
            Entry(
                id="mcp-check",
                name="Sign-in check: when a client cannot connect",
                keys=("MCP_* and KEYCLOAK_* (.env)",),
                default="nothing runs until a button is pressed",
                what=(
                    "Two checks on the panel. The set-up: the settings, what the realm publishes (PKCE, token "
                    "exchange), whether Keycloak takes the gateway's client and its secret, the Keycloak clients "
                    "where the leaver check's client may read them, and MCP_PUBLIC_URL asked as a client asks it. "
                    "One person's token: paste the JSON Keycloak shows under Clients, the client people sign in "
                    "with, Client scopes, Evaluate; it says which of aud, azp, the username and the roles would "
                    "have the person refused, and what to change."
                ),
                why=(
                    "Most sign-ins that fail do so because of the token, and the token is made in Keycloak. The "
                    "roles that let a person in are the ones listed in KEYCLOAK_USER_ROLES, "
                    "KEYCLOAK_SUBSIDIARY_ROLES and KEYCLOAK_ADMIN_ROLES; one of those missing from the "
                    "llm-gateway-access scope's Scope tab is missing from the token, whoever holds it. The "
                    "applications' roles need not be in it: the gateway asks Keycloak for them."
                ),
                tradeoffs=(
                    "What is pasted is read once: not stored, not logged, not in the audit log, and sent nowhere. "
                    "The Evaluate JSON is no credential and is enough for everything but the signature.",
                    "It runs on the gateway's host, so it does not see what a person's machine sees: a firewall or "
                    "a certificate that machine does not trust.",
                    "The exchange for an application is not tried here: a server's Test does that, and the MCP "
                    "preflight script with --token FILE --exchange does it for another person.",
                ),
            ),
            Entry(
                id="mcp-servers",
                name="MCP servers: registering, testing and switching one on",
                keys=("mcp_servers.toml (CONFIG_DIR)",),
                default="no file: no server",
                what=(
                    "The MCP servers card, on the admin's MCP gateway panel (/admin/mcp), edits the registry "
                    "file. Add server opens a window "
                    "with three things to fill: an ID (a short name you choose, such as orders: the server's "
                    "tools are named orders__<tool>, and the log and the Status tab call it by this), the "
                    "address of its MCP endpoint, and the application's Keycloak client ID (the client the "
                    "gateway asks Keycloak for a token for, and whose roles decide who is offered the server). "
                    "The rest is optional: a title and a description (what a model reads of the source; empty, "
                    "the server's own words are used), keywords (more words the tool search finds it by, such "
                    "as what people call it in Chinese when the server describes itself in English), roles "
                    "(only people holding one of these roles of the application's client; empty, any role of "
                    "it), the time a call may take, and owners (usernames of the people who look after the server: "
                    "each sees it in the MCP section of their own dashboard and can run Test and Check contract "
                    "there with their own sign-in, but not change or switch it). A row's buttons edit an entry, switch it on or off and "
                    "remove it. Test tries one server now: its "
                    "address without a token, and, when your own sign-in holds a role of the application's "
                    "client, the token exchange at Keycloak and the server's tool list with the exchanged token. "
                    "Check contract goes through the points of docs/mcp-gateway/downstream.md: it says which the "
                    "server keeps, which it breaks and how to correct it, and lists those only its team can show."
                ),
                why=(
                    "So that a server is added without a shell on the gateway's host, one at a time: registered "
                    "switched off, tested, and only then offered to people. While an entry is off nobody is "
                    "offered it and nothing is sent to it, but Test still tries it."
                ),
                tradeoffs=(
                    "Test never calls a tool: a tool may write. It proves the address, Keycloak's exchange and "
                    "the tool list for you, not that every person's role is set up, nor that a tool works.",
                    "Test runs with your own sign-in. Without a role of the application's client the gateway "
                    "would not offer you the server, so nothing is asked in your name and only the address is "
                    "checked; the preflight script with the token of someone who holds a role proves the rest.",
                    "Check contract is not proof of the points it lists for the team: what data a person may see, "
                    "how arguments are checked and what an empty result says would need a tool to be called.",
                    "A test by exchange leaves a token exchange in your name in Keycloak's events, as a call "
                    "from an MCP client would.",
                    "A server is tested by its id, with the address the registry holds: the page never "
                    "connects to an address typed into a request. Save first, then test.",
                    "The page writes the whole file again, so comments in it are not kept. It starts from the "
                    "file on disk: one that does not validate (a hand edit gone wrong) is not overwritten, and "
                    "the card says what to correct.",
                    "What Keycloak needs per server: the application's client with a role, the role given to "
                    "each person (it counts within a minute, without a new sign-in), and an application "
                    "that checks a token's aud rather than its azp (docs/mcp-gateway/keycloak.md).",
                    "Every change and every test is in the audit log.",
                    "On the panel's MCP gateway card, a token exchange Keycloak refuses for one application (the "
                    "person has no role in it) is shown as answered, not as failing: only Keycloak not being "
                    "reached, or refusing the gateway's own client or secret, is a connection that does not work.",
                ),
            ),
        ),
    ),
    Section(
        id="clients",
        title="Client rules and announcements",
        where="Clients → Client rules, Model changes",
        href="/admin#clients",
        intro="How accounts are told about a client setting they should change. What a rule detects is code; what you set here is how its accounts are told.",
        entries=(
            Entry(
                id="client-rule-action",
                name="Notice or Remind",
                keys=("client_rule_settings.action",),
                default="notice",
                what="Notice shows the violation on the account's dashboard. Remind also answers the first violating request of each day with the message, as a 400.",
                why="A dashboard notice is easy to miss for someone who lives in a terminal; the reminder reaches them there.",
                tradeoffs=("Remind is the one client-rule setting that fails a request, once a day, on purpose.",),
            ),
            Entry(
                id="client-monthly-mail",
                name="Monthly reminder and mail",
                keys=("[app].client_rules_monthly_mail",),
                default="off",
                what="On the 1st, mails everyone who still has something open. Otherwise mail goes out only when an admin presses a mail button.",
                why="Nothing is mailed unasked. Per-check automatic mail existed and was retired.",
                tradeoffs=(
                    "Mail leaves in small batches (20 every 10 minutes by default): a burst can look like abuse to a mail server, so a large send takes a while.",
                    "One mail per account about everything it has open, never one per rule.",
                ),
                decided="The owner's decision: no check mails by itself.",
            ),
            Entry(
                id="model-change-switch",
                name="Model change: Show it now / Stop showing",
                keys=("model_changes.shown",),
                default="off",
                what="While on, every account the renames are for sees the announcement and can download a script that renames the model in its settings.",
                why="A switch and no schedule: an announcement is on or it is not, with no second way to say so.",
                tradeoffs=("Nobody has to remember a date, and nobody is told automatically: you switch it on, and off.",),
                decided="The owner's choice.",
            ),
        ),
    ),
    Section(
        id="reports",
        title="Reports and links",
        where="Settings → Weekly reports, Site links",
        href="/admin#settings",
        intro="",
        entries=(
            Entry(
                id="weekly-reports",
                name="Weekly reports",
                keys=("report_schedules",),
                default="off",
                what="Two mails about last week: usage, and Guardrails (what the judge found). Each has its own day, time and recipients.",
                why="Tokens and cost come from the usage record (the bill); latency, errors and verdicts exist only in Langfuse.",
                tradeoffs=(
                    "A report can only be turned on while Langfuse monitoring is on; a due report waits and goes out once it is back.",
                    "Recipients are company mailboxes only, or the gateway could be made to mail usage figures elsewhere.",
                    "Cost is called estimated: it is tokens at the configured prices, not an invoice.",
                ),
            ),
            Entry(
                id="site-links",
                name="Site links",
                keys=("[app].support_bot_url", "[app].install_guide_url"),
                what="The support button shown on every page and the site's install guide link.",
                why="They differ per site, so they are settings rather than code.",
                tradeoffs=("Only http(s) or site-relative addresses are accepted: the link is shown to every signed-in user.",),
            ),
        ),
    ),
)


def entry_ids() -> set[str]:
    """Every anchor the page has: sections and entries."""
    return {section.id for section in SECTIONS} | {e.id for section in SECTIONS for e in section.entries}


def documented_keys() -> set[str]:
    """Every storage key some entry names."""
    return {key for section in SECTIONS for e in section.entries for key in e.keys}
