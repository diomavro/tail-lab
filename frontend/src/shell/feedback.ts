import { submitFeedback, type FeedbackKind, type FeedbackRecord } from '../api/client'
import { defineAction } from '../shared/resource'

/* The footer's feedback write, as an action (docs/adr/0038 batch 2): a second
 * send aborts the first, and nothing else does. Its fetcher moves to
 * api/feedback.ts in batch 3. */

export interface FeedbackParams {
  text: string
  kind: FeedbackKind
}

export const sendFeedback = defineAction<FeedbackParams, FeedbackRecord>({
  perform: ({ text, kind }, signal) => submitFeedback(text, kind, signal),
})
