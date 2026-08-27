/**
 * Plain-language help for each page, shown by {@link HelpDialog} (the ? button, or the ? key).
 *
 * ## Who this is written for
 *
 * Someone who has just been added to the org, has never used CodeLens, and is looking at
 * a number like "Health 78" with no idea whether that is good, what moves it, or what
 * they are supposed to do about it. Not for someone who already knows the domain.
 *
 * Three rules the copy follows, because a help panel that breaks them is worse than none:
 *
 * 1. **Say what the number means, then what moves it, then what to do.** A definition on
 *    its own ("branch density across symbols") tells a reader nothing actionable.
 * 2. **Name the honest limits.** Where a score is a heuristic, or a zero means "we could
 *    not measure this" rather than "this is bad", say so. A reader who discovers a
 *    caveat on their own stops trusting the rest of the number.
 * 3. **No marketing.** "Powerful insights" is noise. Every sentence should survive the
 *    question "so what would I do differently?"
 */

/** One labelled explanation inside a help section. */
export interface HelpEntry {
  /** What the reader sees on screen — match the UI label exactly. */
  term: string;
  /** What it means, what moves it, and what to do about it. */
  body: string;
}

/** Help for one page. */
export interface HelpTopic {
  /** Page name, as it appears in navigation. */
  title: string;
  /** One sentence: what this page is for. */
  summary: string;
  /** The things on the page a newcomer will not recognise. */
  entries: HelpEntry[];
  /** Optional caveats worth reading before trusting the page. */
  caveats?: string[];
}

const OVERVIEW: HelpTopic = {
  title: "Repository overview",
  summary:
    "A scorecard for the whole repository at its last indexed commit, and the files most " +
    "worth your attention.",
  entries: [
    {
      term: "Health",
      body:
        "A single 0–100 roll-up of the four scores below it. Higher is better. It is a " +
        "starting point for a conversation, not a grade — a repository at 78 with one " +
        "terrible module and a repository at 78 that is uniformly mediocre need very " +
        "different work, which is why the watch list sits next to it.",
    },
    {
      term: "Risk",
      body:
        "How likely a change here is to cause a problem, 0–100, where higher is worse. " +
        "It combines how tangled a file is with how many other things depend on it. A " +
        "complicated file nothing imports is low risk; a simple file everything imports " +
        "is not.",
    },
    {
      term: "Complexity",
      body:
        "How many decision points the average symbol has — every if, loop, and catch is " +
        "one more path through the code, and one more path to test. Lower is better. " +
        "Single digits are healthy. It measures shape, not quality: clear code with " +
        "many branches still scores high.",
    },
    {
      term: "Security",
      body:
        "Static analysis findings and known-vulnerable dependencies, weighted so a " +
        "critical counts far more than a warning. 100 means nothing was found — which " +
        "is not the same as nothing being there. It is the floor, not the ceiling.",
    },
    {
      term: "Test coverage",
      body:
        "The share of symbols that something in a test file reaches, followed through " +
        "the dependency graph. This is not line coverage from a test run — no tests are " +
        "executed. It answers 'is this code connected to a test at all', which is a " +
        "cruder but much cheaper question.",
    },
    {
      term: "Maintainability",
      body:
        "Derived, not measured: how much complexity headroom is left, and whether the " +
        "complicated parts are contained in a few files or spread everywhere. Spread-out " +
        "complexity scores worse, because there is nowhere to start.",
    },
    {
      term: "Watch list",
      body:
        "The files with the highest risk scores. These are where a bug is most likely to " +
        "hurt, so they are the best candidates for a test, a review, or a refactor — in " +
        "that order of cheapness.",
    },
  ],
  caveats: [
    "Every number describes the last indexed commit, not your working copy.",
    "A score of 0 for test coverage can mean the repository has no tests, or that its " +
      "tests live somewhere the indexer did not look. Check the file list before " +
      "concluding the former.",
  ],
};

const PULL_REQUESTS: HelpTopic = {
  title: "Pull requests",
  summary: "Open pull requests, ordered by how risky the change looks rather than by date.",
  entries: [
    {
      term: "Risk score",
      body:
        "How much this particular change worries us, 0–100. Driven by what the diff " +
        "touches — a small edit to something everything depends on outranks a large edit " +
        "to a leaf file. It is about blast radius, not line count.",
    },
    {
      term: "Findings",
      body:
        "Issues the review found: some from static analysis tools, some from a language " +
        "model reading the diff with the surrounding code for context. Each says where " +
        "it is and why it matters.",
    },
    {
      term: "Severity",
      body:
        "How bad a finding would be if it is real. Only findings at or above the " +
        "configured threshold get posted as comments on GitHub — the rest stay here, so " +
        "the pull request does not fill up with noise.",
    },
    {
      term: "Confidence",
      body:
        "How sure the reviewer is that a finding is real. Low-confidence findings are " +
        "kept but not published. Treat a finding as a question worth asking, not a " +
        "verdict.",
    },
  ],
  caveats: [
    "A model reviews the diff. It is wrong sometimes, in both directions — it invents " +
      "problems, and it misses them. Nothing here replaces reading the code.",
  ],
};

const ARCHITECTURE: HelpTopic = {
  title: "Architecture",
  summary: "What depends on what, drawn from the code rather than from documentation.",
  entries: [
    {
      term: "Nodes and edges",
      body:
        "A node is a module, class or function. An edge means one uses another — an " +
        "import, a call, an inheritance. The graph is built by parsing the code, so it " +
        "reflects what the code actually does, not what a diagram says it should.",
    },
    {
      term: "Cycles",
      body:
        "A loop in the dependency graph: A needs B, B needs A, directly or through a " +
        "chain. Cycles make code hard to test in isolation and hard to change safely, " +
        "because there is no order in which to reason about the parts.",
    },
    {
      term: "Hubs",
      body:
        "Nodes with an unusual number of connections. A hub is not automatically bad — " +
        "a shared utility should be widely used — but it is where a careless change " +
        "reaches furthest.",
    },
  ],
  caveats: [
    "Dynamic dispatch, reflection and runtime plugin loading are invisible to a parser. " +
      "The graph is a good map, not a complete one.",
  ],
};

const IMPACT: HelpTopic = {
  title: "Impact analysis",
  summary: "If you changed this one thing, what else could break.",
  entries: [
    {
      term: "Direct dependents",
      body:
        "One hop away — they use the symbol themselves. If your change alters behaviour, " +
        "these break first, and they are what to read before you commit.",
    },
    {
      term: "Indirect dependents",
      body:
        "Two or more hops away, reached through something else. They break in ways that " +
        "are harder to trace back, because nothing in them mentions what you changed.",
    },
    {
      term: "Affected API endpoints",
      body:
        "HTTP routes that can reach this symbol. These are the parts of the fallout " +
        "someone outside your team would notice — breaking one is somebody else's " +
        "outage, not just a failed test.",
    },
    {
      term: "Affected tests",
      body:
        "Tests that cover something in the blast radius. Run these first. Zero here does " +
        "not mean the change is safe — it means nothing would catch it if it were wrong, " +
        "which is a reason for more care, not less.",
    },
  ],
  caveats: [
    "Reachability is computed from the dependency graph, so it inherits the graph's " +
      "blind spots around dynamic calls.",
  ],
};

const CODE: HelpTopic = {
  title: "Code explorer",
  summary: "Browse the indexed files and symbols, and see where each symbol is used.",
  entries: [
    {
      term: "Symbols",
      body:
        "The functions, classes and methods found in a file, with the line they start " +
        "on. Selecting one shows what it references and what references it.",
    },
    {
      term: "Where the code comes from",
      body:
        "CodeLens does not keep a copy of your source. File contents are fetched from " +
        "GitHub when you open them, using the App installation's own permissions — so " +
        "you see exactly what you would see on GitHub, and nothing is stored here.",
    },
  ],
};

const ASSISTANT: HelpTopic = {
  title: "Assistant",
  summary: "Ask questions about this repository and get answers grounded in its code.",
  entries: [
    {
      term: "Citations",
      body:
        "Every answer lists the files and line ranges it was built from. If an answer " +
        "has no citations it is not grounded in your code — treat it with suspicion.",
    },
    {
      term: '"I don\'t see that in the indexed code"',
      body:
        "The honest answer when retrieval found nothing relevant. It means the question " +
        "did not match anything indexed — often because the wording does not resemble " +
        "the code. Naming a symbol, class or file path exactly usually fixes it.",
    },
    {
      term: "What it can see",
      body:
        "Only the last indexed commit of this one repository. Not your branch, not your " +
        "uncommitted work, and not other repositories.",
    },
  ],
  caveats: [
    "Answers come from a language model. Check the citations before acting on anything " +
      "that matters.",
  ],
};

const REPOSITORIES: HelpTopic = {
  title: "Repositories",
  summary: "Every repository connected to your organisation, and the state of its index.",
  entries: [
    {
      term: "Never indexed",
      body:
        "Connected but not yet analysed. Most numbers stay blank until the first index " +
        "finishes — there is nothing to compute them from. Run Analyze to start.",
    },
    {
      term: "Analyze",
      body:
        "Clones the repository, parses it, and builds the symbol index and dependency " +
        "graph. A few minutes for a typical repository. The working copy is deleted as " +
        "soon as it finishes.",
    },
    {
      term: "Show disconnected",
      body:
        "Also lists repositories the GitHub App has lost access to. Their history is " +
        "kept so old analyses still resolve; they simply will not be analysed again.",
    },
  ],
};

const SETTINGS: HelpTopic = {
  title: "Repository settings",
  summary: "Per-repository configuration, and how to disconnect it.",
  entries: [
    {
      term: "Analysis enabled",
      body:
        "Turn this off to stop analysing new pull requests while keeping everything " +
        "already indexed. This is what you want for a repository that has gone quiet — " +
        "deleting loses the history.",
    },
    {
      term: "Delete",
      body:
        "Irreversible, and it takes everything derived from the repository with it: " +
        "versions, symbols, pull requests, analyses and findings. It does not touch " +
        "anything on GitHub.",
    },
  ],
};

const DASHBOARD: HelpTopic = {
  title: "Dashboard",
  summary: "Across every connected repository: what is open, what is risky, what needs looking at.",
  entries: [
    {
      term: "Watch list",
      body:
        "Repositories whose health has the most room to improve. A starting point for " +
        "the week, not a ranking of teams.",
    },
    {
      term: "Open pull requests",
      body:
        "Open pull requests across all repositories, most recent first, with the risk " +
        "score from their analysis where one has run.",
    },
  ],
};

/**
 * Route segment to help topic.
 *
 * Keys are the last meaningful segment of the path, so `/repositories/:id/impact` and
 * `/repositories/:id` both resolve without a route table to keep in sync.
 */
export const HELP_TOPICS: Record<string, HelpTopic> = {
  dashboard: DASHBOARD,
  repositories: REPOSITORIES,
  overview: OVERVIEW,
  pulls: PULL_REQUESTS,
  architecture: ARCHITECTURE,
  code: CODE,
  impact: IMPACT,
  assistant: ASSISTANT,
  settings: SETTINGS,
};

/** Resolve the help topic for a pathname, or `null` when the page has none. */
export function helpForPath(pathname: string): HelpTopic | null {
  const parts = pathname.split("/").filter(Boolean);

  if (parts.length === 0) {
    return DASHBOARD;
  }
  const first = parts[0] ?? "";
  if (first !== "repositories") {
    return HELP_TOPICS[first] ?? null;
  }
  // /repositories                    -> the list
  // /repositories/:id                -> that repository's overview
  // /repositories/:id/<section>      -> the section
  if (parts.length === 1) {
    return REPOSITORIES;
  }
  if (parts.length === 2) {
    return OVERVIEW;
  }
  return HELP_TOPICS[parts[2] ?? ""] ?? OVERVIEW;
}
