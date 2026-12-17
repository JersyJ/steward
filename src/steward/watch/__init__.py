"""Steward Watch: the check for new work shown in the Steward inbox, one item per thing needing attention.

`steward watch` with no command is the scheduled check; a systemd user timer runs it every 5 minutes on
workdays (its schedule should cover the profile's working hours), and no model runs. A check saves its
items in the state folder (sent.json, open.json), and the laptop worker (`steward worker`) reads them, makes
the plans and records Ignore and Snooze through the same functions as `steward watch answer` and
`steward watch snooze`. What a check prints goes only to the timer's journal. Every source is read-only:
nothing is marked read, answered or approved. The first run records what exists as seen and prints one
line saying so.

Sources:

- the support mailbox of the profile, when it has one (threads already answered are skipped);
- the owner's own inbox: a mail a person wrote with the owner in To, one item per thread, only while the
  owner's own mail is not the newest in the thread; automated senders, HR and salary mail, the profile's skip
  patterns, meeting mails, protected mails and what other sources cover are left out;
- unread Teams mentions and replies (with the chat ref when m365 prints it), and 1:1, group and meeting chats
  unread for 5 minutes (once until the owner reads them; not when the newest message is over 30 days old;
  chats muted in Teams only through mentions);
- the profile's alert channels (every 30 minutes, grouped; a batch of only resolved alerts waits for the
  next fired one);
- the owner's own "@ai" requests in the profile's request chats (every check, one read per chat; only
  messages with the owner's Teams user id that hold "@ai" as a word outside links and addresses, one item
  each, kind request, open until answered or ignored; posts the steward sent under the owner's name, as its
  records in STEWARD_STATE list them, never count);
- unread GitHub notifications on the profile's GitHub host (with the facts of each pull request; mentions on
  the owner's own pull requests only when a colleague commented);
- deployments a colleague started that wait for the owner's approval (reminded once after 2 hours; a run is
  left out while a newer run of the same workflow and branch waits);
- snoozed items whose time has come.

For a mail, chat or mention about GitHub or Copilot that names an address of the support mailbox's people
domain, the context adds a check of that managed account: whether it exists, its Copilot seat and last
sign-in, and its GitHub Enterprise licence (read only, at most 3 per check).

The first check of each day adds a morning summary: today's meetings, the deployments that bots or the owner
started and that still wait, and the az and gcloud logins that need a new sign-in (each once until it works
again; asking each saved login for a token every morning also renews it). The first check after the evening
hour adds the end of the day: items sent since the last such list that the owner did not answer and that
still look open, unsent Teams drafts and support mailbox drafts, and a mute offer for what the owner answered
"no" 3 times in 7 days. When the last workday had no such list, the morning summary brings it. `steward watch
open` prints the list on request. The summaries, the problems, the lines that a failed source works again and
a crash line are also saved as notices in notices.json, which the Steward inbox shows above its list.

Items are numbered per day: a new item gets the next number and keeps it all day (a snoozed one too), and
every output that is printed anyway ends with today's unanswered items that still look open, under "Still
open". The first check of a day numbers what is still open from the last workday first.

State: ~/.local/state/steward-watch, or STEWARD_WATCH_STATE (answers.json is written only by `answer` and
`snooze`, so a running check never overwrites it; notices.json only by a check, under its lock). The owner's
names, addresses, chats, channels, hosts and hours come from the profile (`steward.profile`).
"""

from steward.watch.reader import SNOOZE_FOR, OpenItem, Report, StewardWatch

__all__ = ["SNOOZE_FOR", "OpenItem", "Report", "StewardWatch"]
