/**
 * Every error the API returns has the same shape, modelled on Stripe's:
 *   { "error": { "type": "...", "code": "...", "message": "...", "param": "..." } }
 * Clients branch on `type`/`code`, never on the message text.
 */
export type ErrorType =
  | "invalid_request_error" // the client sent something wrong (4xx)
  | "idempotency_error"     // misuse of an idempotency key
  | "card_error"            // the card was declined
  | "api_error";            // our fault (5xx); safe to retry with the same key

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    public readonly type: ErrorType,
    public readonly code: string,
    message: string,
    public readonly param?: string,
    public readonly extra?: Record<string, unknown>,
  ) {
    super(message);
  }

  toBody() {
    return {
      error: {
        type: this.type,
        code: this.code,
        message: this.message,
        ...(this.param ? { param: this.param } : {}),
        ...this.extra,
      },
    };
  }
}

export const invalid = (code: string, message: string, param?: string) =>
  new ApiError(400, "invalid_request_error", code, message, param);

export const notFound = (what: string, id: string) =>
  new ApiError(404, "invalid_request_error", "resource_missing", `No such ${what}: '${id}'`);

/**
 * A transient failure that should be retried with the same idempotency key,
 * for example a network error talking to the processor.
 */
export class RetryableError extends Error {}
