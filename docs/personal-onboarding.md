# Bringing a project onto the personal profile

What a project needs before pworkflow can run a chain on it under the `personal` profile (GitHub), as a checklist,
then the steps for Agent Heron as a worked example. Background: README § Profiles and § Setup, design.md § 19.

## Checklist

1. **The repository is on GitHub.** The repository the chain works in, where its Issues and pull requests live, is
   on GitHub with a default branch (`main`) that has at least one commit. It may be private. Repositories the chain
   never touches need not be on GitHub.
2. **The Spec is reachable.** Either the repository keeps it in its own `spec/` (`spec_dir`), or it is a separate
   GitHub repository (`spec_repo`). A worker sees only two things: the target repository's worktree and the copy of
   the Spec. Anything else it must follow, such as another repository's interface contract, has to be in one of
   them.
3. **No project rule contradicts the flow.** pworkflow pushes branches, opens pull requests, merges a locally checked head after independent review
   and comments on Issues. Implementers and reviewers read the project's AGENTS.md, CLAUDE.md and Spec, and they
   follow what those say. So a rule such as "do not push" or "commit locally only" must change first.
4. **The profile is configured** in `config.json` under `profiles.personal` (format: README § Setup).
   - `operator` is the GitHub login of the token.
   - `secrets_file` is a file holding `{"github": {"token": "…"}}`, mode 600.
   - The Spec (`spec_dir` or `spec_repo`), and `memory_repo` when there is no Spec repository.
   - An entry in `repos` for each repository that may be merged automatically (`auto_merge`), with its local `verify`
     commands. When omitted, pworkflow generates a runtime script that checks the diff for whitespace errors.
5. **The token can do what the loop does.** Use a fine-grained token owned by the operator account, with access to
   the target repositories and the Spec and memory repositories.

   | Repository | Permissions |
   |---|---|
   | target | Contents read and write (push branches, merge); Issues read and write (labels, comments, assignees, `blocked by`); Pull requests read and write; Commit statuses read and Checks read (every tick reads the CI of main and of each open head, with or without `ci`); Actions read, write to rerun failed jobs (only where `ci` is on) |
   | Spec repository | Contents read |
   | memory repository | Issues read and write (the memory Issue, its label and comments) |

   Optional: Administration read on the target. It lets classic branch protection's approval count be read; without
   it, only rulesets count.

   GitHub's permissions table (read 2026-11-29) confirms these: Commit statuses for the combined status, Metadata for
   branch rules, Contents for the merge and branches, Issues for labels and `blocked by`, and Actions for jobs, logs
   and reruns. The rows for check runs, opening a pull request and `git push` were not shown there. A 403 response
   names the permission it wanted in its `X-Accepted-GitHub-Permissions` header, and pworkflow puts that name at the
   start of the error (`token needs statuses=read: …`).
6. **Check:**
   - `python3 -m pwf profile` lists the profiles and each repository's Spec.
   - `python3 -m pwf --profile personal doctor` checks:
     - the token user;
     - each Spec, and its directory;
     - that the CI of each target repository's main can be read (the chain's own repository, or each one in `repos`);
     - the CLIs and the memory Issue.

     A missing permission shows as a ✗ line naming it.
7. **Issues and the chain.**
   - Write the child Issues with their acceptance criteria in the body, and set their order with native `blocked by`.
   - Create the root: `python3 -m pwf --profile personal adopt <owner>/<repo> --title "…" --issues <a>-<b>`.
   - Preview it with `status <owner>/<repo>#<root>`, which is read-only.
   - Add `pwf/go` to the root, then `run … --shadow`, then `run …`.

## Worked example: Agent Heron (2026-11-29, not started)

Where it stands:
- `~/Developer/agent-heron/` holds three standalone repositories:
  - `spec/`: the roadmap, the rules and `contracts/douyin-mcp.md`; it has no remote.
  - `douyin4u/`: on GitHub, public, with 292 local commits not pushed.
  - `reference/`: v1, local only.
- wechat-heron is a local repository at `~/Developer/wechat-heron`. Its Spec is in its own `spec/`.
- The agent's repository does not exist yet.

The roadmap's next row that pworkflow can deliver is row 1: an MCP client on wechat-heron's interface, and a fake
server of it. Row 10k is not for pworkflow: douyin4u's remaining live checks need the user, a second account, noVNC
and a phone.

1. **Push the Spec as a private repository:** `agent-heron/spec` (83 commits) to `nyaaorick/heron-spec`.
2. **Create the agent's repository:** `nyaaorick/heron-agent`, private, with an initial commit so that `main`
   exists. The user decides its language and test command first.
3. **Let the workers see wechat-heron's interface.** They see only `heron-agent` and the Spec, not
   `wechat-heron/spec/03-contracts-mcp.md`. Either:
   - copy that contract into heron-spec's `contracts/`, beside `douyin-mcp.md` (recommended, since the Spec's layout
     keeps contracts there); or
   - push wechat-heron as a private repository too.
4. **Lift the "no GitHub" rule.** `spec/CLAUDE.md` says "Nothing is pushed to GitHub for now" (the user, 2026-11-16:
   "DONT MIND GH FOR NOW"). Workers and reviewers read it, and it contradicts pushing branches and opening pull
   requests.
5. **Leave douyin4u as it is this round.** Pushing its 292 commits would publish them, and row 1 does not need it.
6. **Configure the profile.** Most of the user's repositories keep their own `spec/`, so that is the profile's
   default, and heron-agent points to heron-spec:

   ```json
   "personal": {
     "operator": "nyaaorick",
     "secrets_file": "~/.config/pworkflow/personal-secrets.json",
     "spec_dir": "spec",
     "memory_repo": "nyaaorick/heron-spec",
     "repos": {
       "nyaaorick/heron-agent": {"auto_merge": true, "spec_repo": "nyaaorick/heron-spec",
                                 "verify": ["<the test command>"]}
     }
   }
   ```

7. **Make the token** (fine-grained, owner nyaaorick, repositories heron-agent and heron-spec):
   - heron-agent: Contents, Issues and Pull requests read and write; Commit statuses and Checks read.
   - heron-spec: Contents read; Issues read and write (the memory Issue lives there).

   Then check with `python3 -m pwf --profile personal doctor`.
8. **Open the chain.**
   - Split row 1 into child Issues on heron-agent, for example the fake server, the client and the end-to-end test.
     Copy the acceptance from the row's Done when, and order them with `blocked by`.
   - Create the root, preview it, and run it:

     ```sh
     python3 -m pwf --profile personal adopt nyaaorick/heron-agent --title "【Heron-01】MCP 客户端与假服务器" --issues 2-4
     python3 -m pwf --profile personal status nyaaorick/heron-agent#1        # read-only
     # add pwf/go to the root, then:
     python3 -m pwf --profile personal run nyaaorick/heron-agent#1 --shadow
     python3 -m pwf --profile personal run nyaaorick/heron-agent#1
     ```
