/**
 * Maps a failed ``GET /me`` to the ``/chat`` outcome.
 *
 * Only a rejected credential (401) means the user is unauthenticated. A
 * 403 is an authorization failure, and any other failure is temporary:
 * a backend outage must never be mistaken for a signed-out session.
 */
export type ChatAccessFailure = "login" | "denied" | "unavailable";

export function chatAccessFailure(status: number): ChatAccessFailure {
  if (status === 401) {
    return "login";
  }

  if (status === 403) {
    return "denied";
  }

  return "unavailable";
}
