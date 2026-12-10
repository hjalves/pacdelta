# Slack notifications

`pacdelta-slack.py` posts every newly published version to a Slack incoming
webhook: the repository, the packages updated, added and removed (with versions) since the
previous version, the database and patch sizes, and a link to the version's
manifest on the status page. It runs after each update
(`ExecStartPost` in the `slack.conf` drop-in) and remembers what it posted in
`/var/lib/pacdelta-slack/state.json`; the first run posts nothing.

Install (as root):

    install -d -m 755 /opt/pacdelta/tools/slack
    install -m 755 pacdelta-slack.py /opt/pacdelta/tools/slack/
    install -m 600 /dev/null /etc/pacdelta/slack.env   # then edit, see below
    install -D -m 644 slack.conf /etc/systemd/system/pacdelta-update.service.d/slack.conf
    systemctl daemon-reload

`/etc/pacdelta/slack.env` (root only: the webhook URL is a secret, never
commit it):

    SLACK_WEBHOOK_URL=https://hooks.slack.com/services/...
    STATUS_URL=https://delta-status.archpkg.org

Test with `--dry-run --resend 2` (prints the last two versions of each
repository) or `--resend 1 --repos extra` (posts one). At most 10 messages
are posted per run; more are summarized in one.
