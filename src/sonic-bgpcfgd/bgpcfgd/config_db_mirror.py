"""
Keep zebra-rs's `sonic` configuration subtree a copy of CONFIG_DB.

zebra-rs started with `--feature sonic` has a subtree, `sonic`, whose
schema is SONiC's own YANG models: every table of CONFIG_DB is there to
be shown, compared and completed in zebra-rs's shell (`vty`). Nothing in
the routing stack reads it. What makes BGP run is still the managers of
this daemon, which translate their tables into `router bgp ...`; this is
the other path, which copies every table as it is.

The copy is whole, not incremental: all of CONFIG_DB goes to zebra-rs as
one document, `{"CONFIG_DB": {...}}`, and zebra-rs replaces the subtree
with it and works out what changed. That keeps the mapping from a row to
a line of configuration in one place, zebra-rs, which has the models.
What is here is only when to copy:

* once at start;
* after CONFIG_DB changes, when it has been quiet for a moment, so that a
  `config reload` or a script writing a hundred rows is one copy and not
  a hundred;
* not at all when what would be sent is what was sent last.

It runs in a thread of its own, beside the Runner's loop: a copy of a
large CONFIG_DB must not hold up a BGP neighbor's configuration, and
`vtyctl apply` from two places is two requests zebra-rs takes in turn.
"""

import hashlib
import json
import os
import tempfile
import threading
import time

from swsscommon import swsscommon

from .log import log_err, log_info, log_notice, log_warn
from .utils import run_command
from .vars import g_debug
from .zebra_rs import VTYCTL

# The key a document is wrapped in to be read as CONFIG_DB by zebra-rs.
WRAPPER = "CONFIG_DB"
# What zebra-rs answers when it has no `sonic` subtree to copy into.
NO_MODELS = "no SONiC models"


def flatten(config):
    """
    CONFIG_DB as ConfigDBConnector.get_config() returns it, as the tables
    of config_db.json: a key of several parts, which comes as a tuple, is
    its parts joined by `|`.
    """
    tables = {}
    for table, rows in config.items():
        out = tables.setdefault(str(table), {})
        for key, fields in rows.items():
            name = "|".join(str(part) for part in key) if isinstance(key, tuple) else str(key)
            out[name] = fields
    return tables


def document(tables):
    """ The document zebra-rs reads as CONFIG_DB. Stable for the same tables. """
    return json.dumps({WRAPPER: tables}, sort_keys=True)


def read_config_db():
    """ All of CONFIG_DB, as flatten() has it. """
    db = swsscommon.ConfigDBConnector(use_unix_socket_path=True)
    db.connect()
    return flatten(db.get_config())


def apply(text):
    """
    Give a document to zebra-rs.
    :return: (True, "") when it was taken, else (False, why)
    """
    fd, tmp_filename = tempfile.mkstemp(dir="/tmp", suffix=".json")
    with os.fdopen(fd, "w") as fp:
        fp.write(text)
    ret_code, out, err = run_command([VTYCTL, "apply", "-f", tmp_filename])
    # `vtyctl apply` exits 0 when the daemon refuses the document and says
    # so on its output (see ZebraRs.write).
    refused = [
        line for line in (out or "").splitlines() + (err or "").splitlines()
        if line.startswith("error reply:")
    ]
    if ret_code == 0 and not refused:
        if not g_debug:
            os.remove(tmp_filename)
        return True, ""
    return False, "; ".join(refused) or "rc=%d out='%s' err='%s'" % (ret_code, out, err)


class ConfigDbMirror(threading.Thread):
    """ Copies CONFIG_DB to zebra-rs at start and after every change. """

    # How long CONFIG_DB has to be quiet before it is copied, and how long
    # a burst of changes may put the copy off.
    QUIET = 0.5
    MAX_WAIT = 5.0
    # How long to wait for a change before looking whether to stop.
    POLL = 1.0
    # How long to wait before trying again after zebra-rs did not answer.
    RETRY = 5.0

    def __init__(self, read=read_config_db, apply=apply, pubsub=None, clock=time.monotonic):
        super(ConfigDbMirror, self).__init__(name="config-db-mirror", daemon=True)
        self.read = read
        self.apply = apply
        self.pubsub = pubsub
        self.clock = clock
        self.sent = None       # digest of the document zebra-rs took last
        self.stopped = threading.Event()
        self.unsupported = False

    def subscribe(self):
        """ Every change of a key of CONFIG_DB, as a keyspace notification. """
        conn = swsscommon.DBConnector("CONFIG_DB", 0, False)
        pubsub = conn.pubsub()
        pubsub.psubscribe("__keyspace@%d__:*" % conn.getDbId())
        # The connection is the pubsub's: it must live as long.
        self.conn = conn
        return pubsub

    def copy(self):
        """
        Copy CONFIG_DB to zebra-rs unless it has it already.
        :return: True when zebra-rs has what CONFIG_DB holds now
        """
        tables = self.read()
        text = document(tables)
        digest = hashlib.sha256(text.encode()).hexdigest()
        if digest == self.sent:
            return True
        ok, why = self.apply(text)
        if ok:
            self.sent = digest
            log_info("config-db mirror: copied %d tables, %d rows"
                     % (len(tables), sum(len(rows) for rows in tables.values())))
            return True
        if NO_MODELS in why:
            # zebra-rs runs without `--feature sonic`, or without the
            # models: there is nowhere to copy to, now or later.
            log_notice("config-db mirror: zebra-rs has no `sonic` subtree, not mirroring (%s)" % why)
            self.unsupported = True
            return False
        log_err("config-db mirror: zebra-rs did not take CONFIG_DB: %s" % why)
        return False

    def changed(self, timeout):
        """ Whether CONFIG_DB changed within `timeout` seconds. """
        try:
            message = self.pubsub.get_message(timeout)
        except Exception as exc:  # a lost connection: say so and look again
            log_warn("config-db mirror: waiting for changes failed: %s" % exc)
            time.sleep(min(timeout, 1.0))
            return False
        return bool(message) and message.get("type") in ("pmessage", "message")

    def settle(self):
        """
        A change was seen: wait until CONFIG_DB has been quiet for QUIET,
        or MAX_WAIT has passed since the change.
        """
        deadline = self.clock() + self.MAX_WAIT
        while not self.stopped.is_set() and self.clock() < deadline:
            if not self.changed(self.QUIET):
                return

    def stop(self):
        self.stopped.set()

    def run(self):
        if self.pubsub is None:
            self.pubsub = self.subscribe()
        # Subscribed first, copied second: a change between the two is
        # seen, and at worst copied twice.
        pending = True
        while not self.stopped.is_set() and not self.unsupported:
            if pending:
                pending = not self.copy()
                if pending and not self.unsupported:
                    # zebra-rs did not take it: not for want of a change.
                    self.stopped.wait(self.RETRY)
                continue
            if self.changed(self.POLL):
                self.settle()
                pending = True
