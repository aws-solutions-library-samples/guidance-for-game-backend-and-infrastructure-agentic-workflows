const VISIBLE_RUNTIME_ERROR =
  /identity verification issue|internal server error|traceback|exception|failed to|could not|couldn['’]t|cannot|can't|(?:don['’]t|do not) have access|access denied|not authorized|unauthorized|timed? out|timeout|throttl|temporarily unavailable|no live data|did not (?:check|retrieve|list|query|inspect)|not checked|not able to (?:reach|retrieve|list|query|inspect)|unable to (?:reach|retrieve|list|query|inspect)|mcp .*error|something went wrong|\b503\b|\b502\b/i;

// Known, documented limitations that a healthy reply states truthfully. A sentence
// is exempt only when it matches every pattern of one limitation and none of
// HARD_FAILURE, so "I can't list your container fleets" or a disclosure that also
// reports a denial or timeout is still a failure. Every other sentence is checked.
const KNOWN_LIMITATIONS: RegExp[][] = [
  // #602: the GameLift utilization and scaling tools reject container fleet IDs.
  [
    /\b(?:container|classic) fleets?\b/i,
    /\b(?:utili[sz]ation|scaling|capacity|metrics|player|session load)\b/i,
    /\b(?:can['’]t|cannot|can not|only support)\b/i,
  ],
];

const HARD_FAILURE =
  /denied|not authori[sz]ed|unauthori[sz]ed|timed? out|timeout|throttl|unavailable|error|exception|traceback|failed|something went wrong|\b50[0-9]\b/i;

// The only wording a limitation may remove before VISIBLE_RUNTIME_ERROR is checked
// again, so any other runtime-error signal in the same sentence still fails it.
const LIMITATION_WORDING = /\b(?:can['’]t|cannot|can not|only support)\b/gi;

function isKnownLimitation(sentence: string): boolean {
  return (
    !HARD_FAILURE.test(sentence) &&
    !VISIBLE_RUNTIME_ERROR.test(sentence.replace(LIMITATION_WORDING, ' ')) &&
    KNOWN_LIMITATIONS.some((patterns) => patterns.every((pattern) => pattern.test(sentence)))
  );
}

function withoutKnownLimitations(reply: string): string {
  return reply
    .split(/(?<=[.!?])\s+|\n+/)
    .filter((sentence) => !isKnownLimitation(sentence))
    .join(' ');
}

export function assertHealthySpecialistReply(reply: string, expectedTerms: string[], specialist: string): void {
  const normalized = reply.trim();
  if (!normalized || VISIBLE_RUNTIME_ERROR.test(withoutKnownLimitations(normalized))) {
    throw new Error(`${specialist} reply surfaced a runtime error: ${normalized.slice(0, 200)}`);
  }

  const lower = normalized.toLowerCase();
  if (!expectedTerms.some((term) => lower.includes(term.toLowerCase()))) {
    throw new Error(
      `${specialist} reply looks off-topic (expected one of ${JSON.stringify(expectedTerms)}): ` +
        normalized.slice(0, 200),
    );
  }
}
