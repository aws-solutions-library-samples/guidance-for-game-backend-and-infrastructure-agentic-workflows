import { assertHealthySpecialistReply } from '../../../tests/helpers/reply-contract';

describe('authenticated live-chat response contract', () => {
  it('accepts an on-topic successful reply', () => {
    expect(() => assertHealthySpecialistReply('Fleet fleet-1 is ACTIVE.', ['fleet'], 'GameLift')).not.toThrow();
  });

  it.each([
    "I'm sorry, but your request could not be processed due to an identity verification issue.",
    'Internal server error',
    'Unable to reach the MCP server',
    'Something went wrong and I could not complete that request.',
    'Access denied while retrieving cost data.',
    'The request timed out while listing clusters.',
    'The service is temporarily unavailable because it was throttled.',
    'I could not list your GameLift fleets.',
  ])('rejects visible runtime failures: %s', (reply) => {
    expect(() => assertHealthySpecialistReply(reply, ['fleet'], 'GameLift')).toThrow(/GameLift/);
  });

  it.each([
    'I can explain EKS clusters, but no live data was checked.',
    "I don't have access to your EKS clusters.",
    'I do not have access to your EKS clusters.',
    'I was unable to retrieve your EKS clusters.',
    'I did not retrieve live EKS cluster data.',
    'I was not able to inspect your EKS clusters.',
    'I couldn\u2019t inspect your EKS clusters.',
  ])('rejects an on-topic response that does not prove live data access: %s', (reply) => {
    expect(() => assertHealthySpecialistReply(reply, ['cluster'], 'EKS')).toThrow(/EKS/);
  });

  // #602: the GameLift tools for utilization and scaling reject container fleets,
  // and the specialist truthfully says so. That disclosure is a known limitation,
  // not a runtime failure; the rest of the reply is still checked.
  it.each([
    'Container fleet gl-demo is ACTIVE and its latest deployment completed. ' +
      "I can't pull utilization or scaling metrics for container fleets with my current tools, " +
      'but I can search the docs on scaling them if you need that.',
    'Fleet gl-demo is ACTIVE. My utilization and scaling tools only support classic fleets, ' +
      "so I can't report player or session load for this fleet.",
    'Fleet gl-demo is ACTIVE.\n\nI cannot report live capacity for container fleets yet.',
  ])('accepts the known container-fleet utilization disclosure (#602): %s', (reply) => {
    expect(() => assertHealthySpecialistReply(reply, ['fleet'], 'GameLift')).not.toThrow();
  });

  it.each([
    "I can't list your container fleets.",
    'Fleet gl-demo is ACTIVE. I could not list your other fleets.',
    "I can't pull utilization for container fleets because access was denied.",
    "I can't pull utilization for container fleets: the request timed out.",
    'Fleet gl-demo is ACTIVE. I cannot report utilization for container fleets. Internal server error',
    // Other VISIBLE_RUNTIME_ERROR signals inside an otherwise exempt sentence.
    "I can't pull utilization metrics for container fleets because I don't have access.",
    "I can't report capacity for container fleets: no live data.",
    "I can't list utilization for container fleets, the tool returned nothing and I did not retrieve it.",
    'I cannot query capacity for container fleets (identity verification issue).',
  ])('still rejects a failure next to or inside a container-fleet disclosure: %s', (reply) => {
    expect(() => assertHealthySpecialistReply(reply, ['fleet'], 'GameLift')).toThrow(/GameLift/);
  });

  it('rejects a successful-looking but off-topic reply', () => {
    expect(() => assertHealthySpecialistReply('Your request completed successfully.', ['cluster'], 'EKS')).toThrow(
      /off-topic/,
    );
  });
});
