/**
 * Fault injection, used by the tests to prove the system stays correct when
 * things break at the worst possible moment.
 *
 * Named points are sprinkled through the code. A test arms a point with a
 * count ("fail the next 2 times") or a probability ("fail 10% of the time").
 */
export type FaultPoint =
  // The processor is unreachable; nothing was charged.
  | "processor.network_error"
  // The processor charged/refunded the card, but the response never reached us.
  | "processor.response_lost"
  // Our process dies right after the processor call, before saving the result.
  | "confirm.crash_after_processor"
  | "refund.crash_after_processor"
  // Our process dies after reserving refund funds in the ledger.
  | "refund.crash_after_ledger";

/** Simulates the process dying. Code above it must not clean anything up. */
export class SimulatedCrash extends Error {
  constructor(public readonly point: FaultPoint) {
    super(`simulated crash at ${point}`);
  }
}

type Rule = { remaining?: number; probability?: number };

export class Faults {
  private rules = new Map<FaultPoint, Rule>();
  readonly fired = new Map<FaultPoint, number>();

  inject(point: FaultPoint, rule: Rule): this {
    this.rules.set(point, { ...rule });
    return this;
  }

  clear(): void {
    this.rules.clear();
  }

  /** Returns true if the fault should fire at this point now. */
  shouldFire(point: FaultPoint): boolean {
    const rule = this.rules.get(point);
    if (!rule) return false;
    let fire = false;
    if (rule.remaining !== undefined) {
      fire = rule.remaining > 0;
      if (fire) rule.remaining--;
    } else if (rule.probability !== undefined) {
      fire = Math.random() < rule.probability;
    }
    if (fire) this.fired.set(point, (this.fired.get(point) ?? 0) + 1);
    return fire;
  }

  /** Throws SimulatedCrash if armed. */
  crashPoint(point: FaultPoint): void {
    if (this.shouldFire(point)) throw new SimulatedCrash(point);
  }
}
