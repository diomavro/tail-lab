import { useState, type FormEvent } from 'react'
import type { FeedbackKind } from '../api/client'
import { useAction } from '../shared/useAction'
import { sendFeedback } from './feedback'

export function FeedbackPanel() {
  const [text, setText] = useState('')
  const [kind, setKind] = useState<FeedbackKind>('issue')
  const [sent, send] = useAction(sendFeedback)
  // The outcome the reader typed over: once they edit again, "Saved." or the
  // error no longer describes the box, so it stops showing.
  const [dismissed, setDismissed] = useState<typeof sent | null>(null)
  const state = sent === dismissed ? ({ status: 'idle' } as const) : sent
  // A send that lands clears the box, once per outcome (React's "information
  // from previous renders" pattern, not an effect).
  const [seen, setSeen] = useState(sent)
  if (seen !== sent) {
    setSeen(sent)
    if (sent.status === 'ready') setText('')
  }

  const handleTextChange = (value: string) => {
    setText(value)
    if (state.status !== 'idle' && state.status !== 'loading') setDismissed(sent)
  }

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault()
    const trimmed = text.trim()
    if (!trimmed) return
    send({ text: trimmed, kind })
  }

  return (
    // Rendered inside .putlab-root, so it wears the workspace's own classes --
    // App.css's `.tile` chrome would print a bordered card in the middle of a
    // page whose whole argument is that hierarchy comes from type, not boxes.
    <div className="pl-feedback">
      <div className="pl-kicker" style={{ marginBottom: 8 }}>
        Feedback
      </div>
      <form onSubmit={handleSubmit} className="pl-feedback-form">
        <fieldset className="pl-feedback-kind">
          <label>
            <input
              type="radio"
              name="feedback-kind"
              value="big_picture"
              checked={kind === 'big_picture'}
              onChange={() => setKind('big_picture')}
            />
            Big-picture / goal (permanent)
          </label>
          <label>
            <input
              type="radio"
              name="feedback-kind"
              value="issue"
              checked={kind === 'issue'}
              onChange={() => setKind('issue')}
            />
            Bug / issue (until fixed)
          </label>
        </fieldset>
        <textarea
          className="pl-input"
          value={text}
          onChange={(e) => handleTextChange(e.target.value)}
          placeholder="What should the daily agent know?"
          aria-label="Feedback"
          maxLength={4000}
          rows={2}
          disabled={state.status === 'loading'}
        />
        <button
          type="submit"
          className="pl-btn pl-btn-secondary"
          disabled={state.status === 'loading' || !text.trim()}
        >
          {state.status === 'loading' ? 'Submitting…' : 'Send feedback'}
        </button>
        {state.status === 'ready' && <p className="pl-micro">Saved.</p>}
        {(state.status === 'error' || state.status === 'absent') && (
          <p className="pl-status pl-status-error" role="alert">
            {state.message}
          </p>
        )}
      </form>
    </div>
  )
}
