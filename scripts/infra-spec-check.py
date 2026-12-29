#!/usr/bin/env python3
"""Check a role's argument specs and asserts against the infra inventories.

usage: infra-spec-check.py ROLE_DIR INFRA_DIR [ROLE_NAME]

The infra playbooks (INFRA_DIR/*.yml) say which hosts run the role: every play that lists the role
under roles:, or includes/imports it in its tasks, together with the entry's when: clauses. Each
playbook runs against the inventories the infra Makefile uses for it (PLAYBOOK_INVENTORIES), and
every host there where the condition holds runs the role's tasks/assert.yml and validates
meta/argument_specs.yml (entry point main) with the host's real variables, over a local connection;
nothing touches the hosts. Clauses that test facts, variables the play's pre_tasks set at runtime
(set_fact, register) or group_vars computed from facts count as true: CI knows none of them. Like
infra's pre_tasks the play provides ansible_facts['packages'], here as an empty dict from a stub
module: the runner's real packages say nothing about the hosts, and package_facts needs the package
manager's Python bindings, which the CI image's interpreter lacks. The module also sets the facts of
the interfaces that infra's variables name (lo, eth0), with placeholder addresses for eth0: the CI
image has no ip command, so gathering finds no interfaces there.

A play's literal hosts: pattern (a list joins with ':') limits the hosts; a templated one
("{{ target }}") means all, the infra Makefile's default target. Every entry runs on its own with
its hosts: pattern and its condition, so entries never widen each other's hosts. An imported task
file missing from INFRA_DIR prints a warning. Not modelled: vars: that a play, a roles: entry or
include_role passes to the role (infra passes none to its roles today) and the role's meta/main.yml
dependencies (none of the roles has any; import_role would need them on the roles path).

Failures print the host, the task and the assertion or type error, never variable values (the
inventories hold secrets). Exit 1 on any failure, 0 otherwise, also when no playbook applies the
role. An infra playbook that does not parse, an inventory that does not parse and a play on all
hosts that finds none in an inventory count as failures: they would hide the role's real hosts.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

import yaml

# As in the infra Makefile: site.yml and the other server playbooks run per server inventory with
# --limit '!localhost'; the workstation playbooks use workstations.yml, github.yml localhost.yml.
WORKSTATION_INVENTORIES = ["workstations.yml"]
PLAYBOOK_INVENTORIES = {"github.yml": ["localhost.yml"]}
SERVER_EXCLUDE = {"workstations.yml", "localhost.yml"}
# As in the infra ansible.cfg: the inventories' vars beat group_vars/all. With Ansible's default order
# the check would validate group_vars values that an inventory overrides in the real runs.
PRECEDENCE = "all_plugins_inventory,all_plugins_play,groups_plugins_inventory,groups_plugins_play,all_inventory,groups_inventory"

FACT_CLAUSE = re.compile(r"ansible_facts|\bansible_(distribution|os_family|virtualization|architecture|pkg_mgr|system|kernel|lsb)")
# Module next to the generated play: sets ansible_facts['packages'] to an empty dict and the interface facts
PACKAGES_MODULE = """#!/usr/bin/python
from ansible.module_utils.basic import AnsibleModule


def main():
    module = AnsibleModule(argument_spec={}, supports_check_mode=True)
    module.exit_json(changed=False, ansible_facts={
        "packages": {},
        "lo": {"ipv4": {"address": "127.0.0.1"}},
        "eth0": {"ipv4": {"address": "192.0.2.1"}, "ipv6": [{"address": "fd00::1"}]},
    })


if __name__ == "__main__":
    main()
"""
IMPORT_KEYS = ("ansible.builtin.import_tasks", "ansible.builtin.include_tasks", "import_tasks", "include_tasks")
QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")


class _TagLoader(yaml.SafeLoader):
    """SafeLoader that reads !vault and other custom tags as plain strings."""


_TagLoader.add_multi_constructor("!", lambda loader, suffix, node: loader.construct_scalar(node) if isinstance(node, yaml.ScalarNode) else None)


def load_yaml(path):
    """YAML with !vault and other custom tags read as plain strings (playbooks and vars files)."""
    with open(path, encoding="utf-8") as fh:
        return yaml.load(fh, Loader=_TagLoader)


def fact_derived_vars(infra_dir):
    """group_vars whose value refers to facts (e.g. interfaced from ansible_facts['packages'])."""
    names = set()
    for root, _, files in os.walk(os.path.join(infra_dir, "group_vars")):
        for fname in files:
            if not fname.endswith((".yml", ".yaml")):
                continue
            with open(os.path.join(root, fname), encoding="utf-8") as fh:
                text = fh.read()
            if text.startswith("$ANSIBLE_VAULT"):
                continue
            try:
                data = yaml.load(text, Loader=_TagLoader)
            except yaml.YAMLError:
                continue
            if isinstance(data, dict):
                names.update(k for k, v in data.items() if FACT_CLAUSE.search(json.dumps(v, default=str)))
    return names


def role_name(role_dir, fallback):
    meta = os.path.join(role_dir, "meta", "main.yml")
    if os.path.isfile(meta):
        info = (load_yaml(meta) or {}).get("galaxy_info") or {}
        if info.get("role_name"):
            return info["role_name"]
    return fallback.replace("-", "_")


def as_list(when):
    if when is None:
        return []
    return when if isinstance(when, list) else [when]


def import_path(task, key, infra_dir, base_dir):
    """The task file an import/include task names: next to the including file first, as Ansible looks, then in infra."""
    ref = task.get(key)
    ref = ref.get("file") if isinstance(ref, dict) else ref
    if not infra_dir or not isinstance(ref, str) or "{{" in ref:
        return ref, ""
    near = os.path.join(base_dir or infra_dir, ref)
    return ref, near if os.path.isfile(near) else os.path.join(infra_dir, ref)


def runtime_names(infra_dir, tasks, depth=0, base_dir=None):
    """Variables that tasks set at runtime: set_fact keys and register names, also in imported files."""
    names = set()
    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        if isinstance(task.get("register"), str):
            names.add(task["register"])
        for key in ("ansible.builtin.set_fact", "set_fact"):
            if isinstance(task.get(key), dict):
                names.update(k for k in task[key] if k != "cacheable")
        for key in ("block", "rescue", "always"):
            names |= runtime_names(infra_dir, task.get(key), depth, base_dir)
        for key in IMPORT_KEYS:
            ref, path = import_path(task, key, infra_dir, base_dir)
            if depth < 3 and os.path.isfile(path):
                names |= runtime_names(infra_dir, load_yaml(path), depth + 1, os.path.dirname(path))
            elif depth < 3 and path:
                # e.g. outside the workflow's sparse checkout: its set_fact/register names stay unknown
                print(f"WARNING {ref}: imported task file not found in {infra_dir}, its runtime variables are not known")
    return names


def same_role(ref, name):
    """A role reference (plain name, FQCN, path, hyphenated) that names the role under test."""
    if not isinstance(ref, str) or "{{" in ref:
        return False
    last = re.split(r"[./]", ref.rstrip("/"))[-1]
    return name in {ref, last, ref.replace("-", "_"), last.replace("-", "_")}


def walk_tasks(tasks, inherited=(), infra_dir=None, depth=0, base_dir=None):
    """Every task with the when clauses of its enclosing blocks plus its own, imported task files followed."""
    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        when = [*inherited, *as_list(task.get("when"))]
        if any(k in task for k in ("block", "rescue", "always")):
            for key in ("block", "rescue", "always"):
                yield from walk_tasks(task.get(key), when, infra_dir, depth, base_dir)
            continue
        for key in IMPORT_KEYS:
            _, path = import_path(task, key, infra_dir, base_dir)
            if depth < 3 and os.path.isfile(path):
                yield from walk_tasks(load_yaml(path), when, infra_dir, depth + 1, os.path.dirname(path))
        yield task, when


def entry_conditions(infra_dir, name):
    """(playbook, when clauses, runtime names, hosts) per playbook entry that applies the role, and the playbooks that do not parse."""
    derived = fact_derived_vars(infra_dir)
    entries, broken = [], []
    for fname in sorted(os.listdir(infra_dir)):
        if not fname.endswith((".yml", ".yaml")):
            continue
        try:
            plays = load_yaml(os.path.join(infra_dir, fname))
        except yaml.YAMLError as exc:
            broken.append((fname, str(getattr(exc, "problem", None) or "YAML error")))
            continue
        if not isinstance(plays, list):
            continue
        try:
            entries += play_entries(infra_dir, name, fname, plays, derived)
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            where = os.path.relpath(mark.name, infra_dir) + ": " if mark and mark.name else ""
            broken.append((fname, where + str(getattr(exc, "problem", None) or "YAML error")))
    return entries, broken


def play_entries(infra_dir, name, fname, plays, derived):
    """The entries of one playbook; an imported task file that does not parse raises yaml.YAMLError."""
    entries = []
    for play in plays:
        if not isinstance(play, dict) or "hosts" not in play:
            continue
        runtime = derived.union(*(runtime_names(infra_dir, play.get(sec)) for sec in ("pre_tasks", "tasks", "post_tasks")))
        hosts = play["hosts"]
        if isinstance(hosts, list):
            hosts = ":".join(str(h) for h in hosts)
        hosts = hosts if isinstance(hosts, str) and "{{" not in hosts else "all"
        for item in play.get("roles") or []:
            rname = (item.get("role") or item.get("name")) if isinstance(item, dict) else item
            if same_role(rname, name):
                entries.append((fname, as_list(item.get("when") if isinstance(item, dict) else None), runtime, hosts))
        for section in ("pre_tasks", "tasks", "post_tasks"):
            for task, when in walk_tasks(play.get(section), (), infra_dir):
                for key in ("ansible.builtin.include_role", "ansible.builtin.import_role", "include_role", "import_role"):
                    args = task.get(key)
                    if isinstance(args, dict) and same_role(args.get("name"), name):
                        entries.append((fname, when, runtime, hosts))
    return entries


def condition(entries):
    """Jinja test for 'some entry applies the role', fact and runtime clauses dropped."""
    parts = []
    for _, clauses, runtime, _hosts in entries:
        def runtime_only(clause):
            return any(re.search(rf"\b{re.escape(n)}\b", str(clause)) for n in runtime)
        kept = [f"({c})" for c in clauses if not FACT_CLAUSE.search(str(c)) and not runtime_only(c)]
        if not kept:
            return "true"
        parts.append(" and ".join(kept))
    return " or ".join(f"({p})" for p in parts)


def play_text(name, role_dir, cond, hosts="all"):
    spec = os.path.join(role_dir, "meta", "argument_specs.yml")
    has_assert = os.path.isfile(os.path.join(role_dir, "tasks", "assert.yml"))
    tasks = [{
        "name": "Load the role defaults" + (" and run its asserts" if has_assert else ""),
        "ansible.builtin.import_role": {"name": name, "tasks_from": "assert.yml" if has_assert else "main.yml"},
        "when": [cond] if has_assert else [False],
    }]
    if os.path.isfile(spec):
        tasks.append({
            "name": "Validate the argument specs",
            "ansible.builtin.validate_argument_spec": {
                "argument_spec": "{{ (lookup('ansible.builtin.file', %r) | from_yaml).argument_specs.main.options }}" % spec,
            },
            "when": [cond],
        })
    pre = [{"name": "Provide empty package facts (infra's pre_tasks gather the real ones) and interface facts", "infra_spec_packages": {}}]
    return yaml.safe_dump([{"name": f"Infra spec check: {name}", "hosts": hosts, "connection": "local",
                            "gather_facts": True, "pre_tasks": pre, "tasks": tasks}], sort_keys=False)


def failures(output):
    """host, task, reason from default-callback output; values stay out."""
    found, task = [], ""
    for line in output.splitlines():
        m = re.match(r"TASK \[(.*)\]", line)
        if m:
            task = m.group(1)
            continue
        # "failed: [host] (item=...)" for loops; the item text can hold values and is dropped
        m = re.match(r"(?:fatal: \[([^\]]+)\]: FAILED!|failed: \[([^\]]+)\] \(item=.*?\)) => (\{.*\})\s*$", line)
        if not m:
            continue
        host = m.group(1) or m.group(2)
        try:
            res = json.loads(m.group(3))
        except ValueError:
            res = {}
        if res.get("assertion"):
            reason = "assertion failed: " + str(res["assertion"])
        else:
            msg = " ".join(str(res.get("msg", "failed")).split())
            # spec errors name the argument and the type; the rest can quote the value
            msg = re.sub(r"(unable to convert to \w+)[^;]*", r"\1", msg)
            msg = re.sub(r"(got:)[^;]*", r"\1 ***", msg)
            # undefined-variable, missing-attribute and spec errors quote names, not values
            if not re.search(r"is undefined|has no attribute|Validation of arguments failed", msg):
                msg = QUOTED.sub("'***'", msg)
            reason = msg[:400]
        found.append((host, task, reason))
    return found


def main():
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    role_dir, infra_dir = os.path.abspath(sys.argv[1]), os.path.abspath(sys.argv[2])
    name = role_name(role_dir, sys.argv[3] if len(sys.argv) > 3 else os.path.basename(role_dir))
    entries, broken = entry_conditions(infra_dir, name)
    failed = [("-", fname, "playbook does not parse", problem) for fname, problem in broken]
    if not entries:
        for inv, host, task, reason in failed:
            print(f"FAIL {inv} {host}: {task}: {reason}")
        if not failed:
            print(f"{name}: no infra playbook applies this role, nothing to check")
        return 1 if failed else 0
    inv_dir = os.path.join(infra_dir, "inventories")
    inventories = sorted(i for i in os.listdir(inv_dir) if i.endswith((".yml", ".yaml", ".ini")))
    with tempfile.TemporaryDirectory(prefix="infra-spec-") as tmp:
        os.makedirs(os.path.join(tmp, "roles"))
        os.makedirs(os.path.join(tmp, "library"))
        with open(os.path.join(tmp, "library", "infra_spec_packages.py"), "w", encoding="utf-8") as fh:
            fh.write(PACKAGES_MODULE)
        os.symlink(role_dir, os.path.join(tmp, "roles", name))
        for sub in ("group_vars", "host_vars"):
            if os.path.isdir(os.path.join(infra_dir, sub)):
                os.symlink(os.path.join(infra_dir, sub), os.path.join(tmp, sub))
        env = dict(os.environ, ANSIBLE_ROLES_PATH=os.path.join(tmp, "roles"), ANSIBLE_STDOUT_CALLBACK="default",
                   ANSIBLE_CALLBACK_RESULT_FORMAT="json", ANSIBLE_CALLBACK_FORMAT_PRETTY="false", ANSIBLE_NOCOLOR="1",
                   ANSIBLE_INVENTORY_UNPARSED_FAILED="1", ANSIBLE_INVENTORY_ANY_UNPARSED_IS_FAILED="1", ANSIBLE_LOCAL_TEMP=os.path.join(tmp, "tmp"),
                   ANSIBLE_PRECEDENCE=PRECEDENCE)
        # Job containers have no USER; defaults such as lookup('env', 'USER') would come out empty
        env.setdefault("USER", "infra-spec")
        for playbook in sorted({e[0] for e in entries}):
            if playbook.startswith("workstation"):
                invs, limit = WORKSTATION_INVENTORIES, []
            elif playbook in PLAYBOOK_INVENTORIES:
                invs, limit = PLAYBOOK_INVENTORIES[playbook], []
            else:
                invs, limit = [i for i in inventories if i not in SERVER_EXCLUDE], ["--limit", "!localhost"]
            # One run per entry: merged into one play, a when-less entry on one group would open
            # every other entry's hosts and an exclusion (web:!foo) would apply to all joined
            # patterns; as plays of one run, a play whose hosts all fail would end the run
            for hosts, cond in sorted({(e[3], condition([e])) for e in entries if e[0] == playbook}):
                print(f"{name}: applied by {playbook} on {', '.join(invs)}; hosts: {hosts}; host condition: {cond}")
                with open(os.path.join(tmp, "play.yml"), "w", encoding="utf-8") as fh:
                    fh.write(play_text(name, role_dir, cond, hosts))
                for inv in invs:
                    if inv not in inventories:
                        print(f"  WARNING {inv}: no such inventory in {inv_dir}, skipped")
                        continue
                    failed += check_inventory(tmp, env, os.path.join(inv_dir, inv), inv, limit, hosts)
    for inv, host, task, reason in failed:
        print(f"FAIL {inv} {host}: {task}: {reason}")
    return 1 if failed else 0


def check_inventory(tmp, env, inv_path, inv, limit, hosts="all"):
    """Run the generated play against one inventory; failures as (inventory, host, task, reason)."""
    # Extra vars outrank inventory variables: an ansible_connection or ansible_become set in an
    # inventory must never turn this into a real connection or a privilege escalation.
    proc = subprocess.run(["ansible-playbook", "-i", inv_path, *limit,
                           "-e", "ansible_connection=local", "-e", "ansible_become=false",
                           "-e", "ansible_python_interpreter=" + (shutil.which("python3") or "python3"), "play.yml"],
                          cwd=tmp, env=env, capture_output=True, text=True)
    out = proc.stdout + proc.stderr
    found = failures(out)
    recap = re.findall(r"^(\S+)\s+: ok=\d+\s+changed=\d+\s+unreachable=\d+\s+failed=(\d+)\s+skipped=(\d+)", out, re.M)
    checked = [h for h, f, s in recap]
    if proc.returncode != 0 and not found:
        last = [l for l in out.splitlines() if "ERROR" in l or "error" in l.lower()][-1:]
        found = [("-", "ansible-playbook", QUOTED.sub("'***'", last[0]) if last else f"exit {proc.returncode}")]
    if not checked and not found and hosts == "all":
        found = [("-", "inventory", "no hosts, the inventory is empty or the host pattern matches none")]
    print(f"  {inv}: {len(checked)} hosts, {'FAILED' if found else 'ok'}")
    return [(inv, *f) for f in found]


if __name__ == "__main__":
    sys.exit(main())
