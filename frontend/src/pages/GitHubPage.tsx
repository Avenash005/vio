import { useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { GitBranch, GitCommit, GitPullRequest, Lock, Search, Sparkles } from "lucide-react";
import { Badge, statusToTone } from "../components/ui/Badge";
import { Button } from "../components/ui/Button";
import { Card } from "../components/ui/Card";
import { ConfirmModal } from "../components/ui/ConfirmModal";
import { EmptyState, ErrorBanner } from "../components/ui/StatePanels";
import { violetApi } from "../services/api";
import { useAppStore } from "../stores/appStore";

export function GitHubPage() {
  const queryClient = useQueryClient();
  const demoMode = useAppStore((s) => s.demoMode);

  const [orgInput, setOrgInput] = useState("");
  const [ownerInput, setOwnerInput] = useState("");
  const [repoInput, setRepoInput] = useState("");
  const [newBranchName, setNewBranchName] = useState("");
  const [commitMessage, setCommitMessage] = useState("");
  const [selectedPrNumber, setSelectedPrNumber] = useState<number | null>(null);
  const [confirmCommitOpen, setConfirmCommitOpen] = useState(false);

  const authQuery = useQuery({
    queryKey: ["github", "auth", demoMode],
    queryFn: () =>
      demoMode
        ? Promise.resolve({
            token_configured: false,
            authenticated: false,
            username: null,
            scopes: [],
            github_write_enabled: false,
            error: "Demo mode",
          })
        : violetApi.getGitHubAuthStatus(),
  });

  const branchesQuery = useQuery({
    queryKey: ["github", "local-branches", demoMode],
    queryFn: () =>
      demoMode
        ? Promise.resolve({ current_branch: "main", branches: ["main"] })
        : violetApi.listLocalBranches(),
  });

  const diffQuery = useQuery({
    queryKey: ["github", "local-diff", demoMode],
    queryFn: () =>
      demoMode
        ? Promise.resolve({
            target_path: ".",
            branch: "main",
            staged_files: [],
            unstaged_files: [],
            untracked_files: [],
            diff_stat: "",
            diff_text: "",
          })
        : violetApi.inspectLocalDiff(),
  });

  const discoverMutation = useMutation({
    mutationFn: () => violetApi.discoverGitHubRepos(orgInput.trim() || undefined),
  });

  const analyzeMutation = useMutation({
    mutationFn: (vars: { owner: string; repo: string }) =>
      violetApi.analyzeGitHubRepo(vars.owner, vars.repo),
  });

  const prDetailQuery = useQuery({
    queryKey: ["github", "pr-detail", ownerInput, repoInput, selectedPrNumber],
    queryFn: () =>
      violetApi.getPullRequestDetail(ownerInput.trim(), repoInput.trim(), selectedPrNumber!),
    enabled:
      Boolean(ownerInput.trim() && repoInput.trim() && selectedPrNumber !== null) && !demoMode,
  });

  const createBranchMutation = useMutation({
    mutationFn: () => violetApi.createLocalBranch(newBranchName.trim()),
    onSuccess: () => {
      setNewBranchName("");
      void queryClient.invalidateQueries({ queryKey: ["github", "local-branches"] });
    },
  });

  const proposeCommitMutation = useMutation({
    mutationFn: () => violetApi.proposeCommitMessage(),
    onSuccess: (res) => setCommitMessage(res.proposed_message),
  });

  const commitMutation = useMutation({
    mutationFn: (approvedBy: string) =>
      violetApi.commitLocalChanges(commitMessage.trim(), approvedBy),
    onSuccess: () => {
      setConfirmCommitOpen(false);
      setCommitMessage("");
      void queryClient.invalidateQueries({ queryKey: ["github", "local-diff"] });
    },
  });

  const activeError =
    discoverMutation.error ??
    analyzeMutation.error ??
    createBranchMutation.error ??
    proposeCommitMutation.error ??
    commitMutation.error;

  const handleAnalyze = (e: FormEvent) => {
    e.preventDefault();
    if (!ownerInput.trim() || !repoInput.trim() || demoMode) return;
    setSelectedPrNumber(null);
    analyzeMutation.mutate({ owner: ownerInput.trim(), repo: repoInput.trim() });
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-slate-100">
            GitHub Engineering
          </h1>
          <p className="mt-1 text-sm text-slate-400">
            Repository discovery, diff inspection, PR & issue tracking, and approval-gated commits.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Badge tone={authQuery.data?.authenticated ? "success" : "warning"}>
            {authQuery.data?.authenticated
              ? `GitHub: @${authQuery.data.username ?? "authenticated"}`
              : "GitHub Token Unconfigured"}
          </Badge>
          <Badge tone={authQuery.data?.github_write_enabled ? "warning" : "violet"}>
            <Lock className="h-3 w-3" />
            {authQuery.data?.github_write_enabled
              ? "Remote Writes Enabled"
              : "Remote Writes Disabled (Safe Default)"}
          </Badge>
        </div>
      </div>

      {activeError && <ErrorBanner message={activeError.message} />}

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        <Card
          title="Repository Discovery & Analysis"
          subtitle="Browse repositories without exposing credentials"
        >
          <div className="mb-4 flex flex-wrap gap-2 text-xs">
            <input
              type="text"
              value={orgInput}
              onChange={(e) => setOrgInput(e.target.value)}
              placeholder="Optional GitHub org (leave blank for user repos)"
              className="flex-1 rounded-lg border border-charcoal-700 bg-charcoal-950 px-3 py-2 text-slate-100"
            />
            <Button
              size="sm"
              variant="secondary"
              disabled={discoverMutation.isPending || demoMode}
              onClick={() => discoverMutation.mutate()}
            >
              <Search className="h-3.5 w-3.5" />
              Discover Repos
            </Button>
          </div>

          {discoverMutation.data && discoverMutation.data.repositories.length > 0 && (
            <div className="mb-4 max-h-40 space-y-1.5 overflow-y-auto">
              {discoverMutation.data.repositories.map((repo) => (
                <button
                  key={repo.full_name}
                  type="button"
                  onClick={() => {
                    setOwnerInput(repo.owner);
                    setRepoInput(repo.name);
                    analyzeMutation.mutate({ owner: repo.owner, repo: repo.name });
                  }}
                  className="flex w-full items-center justify-between rounded-lg border border-charcoal-700 bg-charcoal-950/60 px-3 py-2 text-left text-xs hover:border-violetstar-500"
                >
                  <span className="font-mono text-slate-100">{repo.full_name}</span>
                  <span className="text-slate-400">{repo.default_branch}</span>
                </button>
              ))}
            </div>
          )}

          <form onSubmit={handleAnalyze} className="flex flex-wrap gap-2 text-xs">
            <input
              type="text"
              value={ownerInput}
              onChange={(e) => setOwnerInput(e.target.value)}
              placeholder="owner"
              className="w-32 rounded-lg border border-charcoal-700 bg-charcoal-950 px-3 py-2 text-slate-100"
            />
            <input
              type="text"
              value={repoInput}
              onChange={(e) => setRepoInput(e.target.value)}
              placeholder="repository"
              className="flex-1 rounded-lg border border-charcoal-700 bg-charcoal-950 px-3 py-2 text-slate-100"
            />
            <Button
              type="submit"
              size="sm"
              variant="primary"
              disabled={analyzeMutation.isPending || demoMode}
            >
              Analyze Repo
            </Button>
          </form>

          {analyzeMutation.data ? (
            <div className="mt-4 space-y-3 text-xs">
              <div className="flex flex-wrap items-center justify-between rounded-lg border border-charcoal-700 bg-charcoal-950/60 p-3">
                <div>
                  <p className="font-mono font-semibold text-slate-100">
                    {analyzeMutation.data.repository.full_name}
                  </p>
                  <p className="text-slate-400">
                    {analyzeMutation.data.repository.description ?? "No description"}
                  </p>
                </div>
                <Badge tone="violet">
                  {analyzeMutation.data.branches.length} branch(es)
                </Badge>
              </div>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div className="rounded-lg border border-charcoal-700 bg-charcoal-950/60 p-3">
                  <p className="mb-1.5 flex items-center gap-1.5 font-medium text-slate-200">
                    <GitPullRequest className="h-3.5 w-3.5 text-violetstar-400" />
                    Open Pull Requests ({analyzeMutation.data.open_pull_requests.length})
                  </p>
                  {analyzeMutation.data.open_pull_requests.length > 0 ? (
                    <div className="space-y-1">
                      {analyzeMutation.data.open_pull_requests.map((pr) => (
                        <button
                          key={pr.number}
                          type="button"
                          onClick={() => setSelectedPrNumber(pr.number)}
                          className="block w-full truncate rounded px-2 py-1 text-left text-slate-300 hover:bg-charcoal-800"
                        >
                          #{pr.number} {pr.title}
                        </button>
                      ))}
                    </div>
                  ) : (
                    <p className="text-slate-500">No open pull requests</p>
                  )}
                </div>

                <div className="rounded-lg border border-charcoal-700 bg-charcoal-950/60 p-3">
                  <p className="mb-1.5 font-medium text-slate-200">
                    Open Issues ({analyzeMutation.data.open_issues.length})
                  </p>
                  {analyzeMutation.data.open_issues.length > 0 ? (
                    <div className="space-y-1">
                      {analyzeMutation.data.open_issues.map((issue) => (
                        <p key={issue.number} className="truncate text-slate-300">
                          #{issue.number} {issue.title}
                        </p>
                      ))}
                    </div>
                  ) : (
                    <p className="text-slate-500">No open issues</p>
                  )}
                </div>
              </div>

              {prDetailQuery.data && (
                <div className="rounded-lg border border-violetstar-500/30 bg-violetstar-600/10 p-3">
                  <div className="flex items-center justify-between">
                    <p className="font-semibold text-slate-100">
                      PR #{prDetailQuery.data.number}: {prDetailQuery.data.title}
                    </p>
                    <Badge tone={statusToTone(prDetailQuery.data.status_state ?? "neutral")}>
                      Checks: {prDetailQuery.data.status_state ?? "none"}
                    </Badge>
                  </div>
                  <p className="mt-1 font-mono text-[11px] text-slate-300">
                    {prDetailQuery.data.head_branch} → {prDetailQuery.data.base_branch} •{" "}
                    {prDetailQuery.data.changed_files.length} changed file(s)
                  </p>
                </div>
              )}
            </div>
          ) : (
            <div className="mt-4">
              <EmptyState
                title="No repository analyzed yet"
                description="Discover repositories or enter an owner/repo above to inspect branches, commits, PRs, and issues."
              />
            </div>
          )}
        </Card>

        <Card
          title="Local Git Branches, Diffs & Approval-Gated Commits"
          subtitle={`Current branch: ${branchesQuery.data?.current_branch ?? "uninitialized"}`}
          action={<GitBranch className="h-4 w-4 text-violetstar-400" />}
        >
          <div className="space-y-4 text-xs">
            <div className="flex flex-wrap gap-1.5">
              {(branchesQuery.data?.branches ?? []).map((b) => (
                <Badge key={b} tone={b === branchesQuery.data?.current_branch ? "violet" : "neutral"}>
                  {b}
                </Badge>
              ))}
            </div>

            <form
              onSubmit={(e) => {
                e.preventDefault();
                if (!newBranchName.trim() || demoMode) return;
                createBranchMutation.mutate();
              }}
              className="flex gap-2"
            >
              <input
                type="text"
                value={newBranchName}
                onChange={(e) => setNewBranchName(e.target.value)}
                placeholder="feat/new-feature-branch"
                className="flex-1 rounded-lg border border-charcoal-700 bg-charcoal-950 px-3 py-2 text-slate-100"
              />
              <Button
                type="submit"
                size="sm"
                variant="secondary"
                disabled={createBranchMutation.isPending || demoMode}
              >
                Create Branch
              </Button>
            </form>

            <div className="rounded-lg border border-charcoal-700 bg-charcoal-950/70 p-3">
              <p className="font-medium text-slate-200">Working Tree Changes</p>
              <p className="mt-1 font-mono text-[11px] text-slate-400">
                Staged: {diffQuery.data?.staged_files.length ?? 0} • Unstaged:{" "}
                {diffQuery.data?.unstaged_files.length ?? 0} • Untracked:{" "}
                {diffQuery.data?.untracked_files.length ?? 0}
              </p>
              {diffQuery.data?.diff_stat && (
                <pre className="mt-2 max-h-28 overflow-auto font-mono text-[11px] text-slate-300">
                  {diffQuery.data.diff_stat}
                </pre>
              )}
            </div>

            <div className="space-y-2">
              <div className="flex items-center justify-between">
                <span className="font-medium text-slate-200">Commit Proposal</span>
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={proposeCommitMutation.isPending || demoMode}
                  onClick={() => proposeCommitMutation.mutate()}
                >
                  <Sparkles className="h-3.5 w-3.5 text-violetstar-400" />
                  Generate Proposal
                </Button>
              </div>
              <textarea
                rows={3}
                value={commitMessage}
                onChange={(e) => setCommitMessage(e.target.value)}
                placeholder="feat(scope): describe your local commit..."
                className="w-full rounded-lg border border-charcoal-700 bg-charcoal-950 px-3 py-2 font-mono text-xs text-slate-100"
              />
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-[11px] text-slate-400">
                  Commits require explicit approval. Direct pushes to main are always blocked.
                </span>
                <Button
                  size="sm"
                  variant="primary"
                  disabled={!commitMessage.trim() || commitMutation.isPending || demoMode}
                  onClick={() => setConfirmCommitOpen(true)}
                >
                  <GitCommit className="h-3.5 w-3.5" />
                  Commit (Approval Required)
                </Button>
              </div>
            </div>
          </div>
        </Card>
      </div>

      <ConfirmModal
        open={confirmCommitOpen}
        title="Approve Local Git Commit"
        description="Confirm staging and committing working tree changes with the proposed commit message."
        confirmLabel="Approve & Commit"
        requireApproverInput={true}
        onCancel={() => setConfirmCommitOpen(false)}
        onConfirm={(approver) => commitMutation.mutate(approver)}
      >
        <pre className="max-h-32 overflow-auto rounded border border-charcoal-700 bg-charcoal-950 p-2 font-mono text-xs text-slate-300">
          {commitMessage}
        </pre>
      </ConfirmModal>
    </div>
  );
}
