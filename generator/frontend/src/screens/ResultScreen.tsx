import DOMPurify from 'dompurify'
import { useEffect, useMemo, useState } from 'react'

// Stats cards people already have in their profile README. A visitor who has
// one needs "replace that line", not "paste this somewhere".
const OTHER_CARDS: [RegExp, string][] = [
  [/github-readme-stats/i, 'github-readme-stats'],
  [/streak-stats|readme-streak/i, 'GitHub Readme Streak Stats'],
  [/github-stats-extended/i, 'github-stats-extended'],
  [/github-profile-summary-cards/i, 'github-profile-summary-cards'],
  [/github-profile-trophy/i, 'github-profile-trophy'],
  [/github-readme-activity-graph/i, 'github-readme-activity-graph'],
]

function sanitizeSvg(raw: string): string {
  return DOMPurify.sanitize(raw, {
    USE_PROFILES: { svg: true, svgFilters: true },
    ADD_TAGS: ['image', 'use', 'clipPath', 'defs', 'style', 'animate', 'animateTransform', 'feDropShadow', 'filter', 'linearGradient', 'stop'],
    ADD_ATTR: ['xlink:href', 'href', 'clip-path', 'viewBox', 'preserveAspectRatio', 'xmlns', 'xmlns:xlink', 'rx', 'ry', 'attributeName', 'from', 'to', 'dur', 'fill', 'stroke-dasharray', 'stroke-dashoffset', 'stroke-linecap', 'stroke-linejoin', 'dominant-baseline', 'letter-spacing', 'opacity', 'filter', 'flood-color', 'flood-opacity', 'stdDeviation'],
  })
}

type Props = {
  username: string
  generating: boolean
  generatedSvg: string | null
  generateError: string | null
  // Owner renders embed as /api/<u>; visitors get /api/<u>?<their settings>.
  // We display whichever URL was used to produce the SVG above, so the
  // snippet they copy matches what they're previewing.
  embedUrl: string
  // 'building' means the SVG above is still the "Building @user's
  // widget…" placeholder; the parent is auto-polling for the real one.
  widgetStatus: 'ready' | 'building' | 'not_found' | 'rate_limited'
  onBack: () => void
  onRegenerate: () => void
  // Manual refetch — same fetch the auto-poll runs, exposed as a button
  // so the user has a way to nudge it if they want.
  onRefresh: () => void
}

export function ResultScreen({ username, generating, generatedSvg, generateError, embedUrl, widgetStatus, onBack, onRegenerate, onRefresh }: Props) {
  const safeSvg = useMemo(() => (generatedSvg ? sanitizeSvg(generatedSvg) : ''), [generatedSvg])
  const [copied, setCopied] = useState(false)
  const fallbackUrl = `${window.location.origin}/api/${encodeURIComponent(username)}`
  const finalUrl = embedUrl || fallbackUrl
  const embedSnippet = `[![${username}](${finalUrl})](${window.location.origin})`
  // The snippet is useless without somewhere to paste it: GitHub only renders a
  // profile README from the repo named exactly after the account. Most people
  // arriving here don't have that repo yet, so offer both paths.
  const profileRepo = encodeURIComponent(username)
  const editReadmeUrl = `https://github.com/${profileRepo}/${profileRepo}/edit/HEAD/README.md`
  const createRepoUrl = `https://github.com/new?name=${profileRepo}&description=${encodeURIComponent('My GitHub profile')}&visibility=public`
  // raw.githubusercontent.com sends Access-Control-Allow-Origin: *, so the
  // browser can read the profile README directly. Any failure leaves the
  // generic hint in place.
  const [found, setFound] = useState<{ repo: string; card: string } | null>(null)
  const otherCard = found?.repo === profileRepo ? found.card : null
  // No profile repo at all: GitHub's new-file page takes ?filename=&value=, so
  // after creating the (empty) repo one click opens a README with the card in it.
  const [noRepo, setNoRepo] = useState<string | null>(null)
  const addReadmeUrl = `https://github.com/${profileRepo}/${profileRepo}/new/main?filename=README.md&value=${encodeURIComponent(embedSnippet + '\n')}`
  useEffect(() => {
    let live = true
    fetch(`https://raw.githubusercontent.com/${profileRepo}/${profileRepo}/HEAD/README.md`)
      .then(r => {
        // A 404 here can also mean readme.md in another case, so only the
        // API's 404 for the repo itself counts as "no repo".
        if (r.status === 404) {
          fetch(`https://api.github.com/repos/${profileRepo}/${profileRepo}`)
            .then(a => { if (live && a.status === 404) setNoRepo(profileRepo) })
            .catch(() => {})
        }
        return r.ok ? r.text() : ''
      })
      .then(text => {
        if (!live || /gh-stats\.com/i.test(text)) return
        const hit = OTHER_CARDS.find(([re]) => re.test(text))
        if (hit) setFound({ repo: profileRepo, card: hit[1] })
      })
      .catch(() => {})
    return () => { live = false }
  }, [profileRepo])

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(embedSnippet)
      setCopied(true)
      setTimeout(() => setCopied(false), 1500)
    } catch {
      /* ignore */
    }
  }

  return (
    <div className="min-h-screen flex flex-col items-center animate-fade-in-up">
      <div className="w-full max-w-3xl px-6 pt-6 flex items-center justify-between">
        <button
          onClick={onBack}
          className="flex items-center gap-1.5 text-xs text-gray-400 hover:text-gray-600 transition-colors"
        >
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
            <path d="M19 12H5M12 19l-7-7 7-7" />
          </svg>
          Back
        </button>
        <button
          onClick={onRegenerate}
          disabled={generating}
          title="Re-render the widget from the most recent cached data. Does not re-fetch from GitHub."
          className="flex items-center gap-1.5 text-xs text-gray-500 hover:text-gray-800 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
        >
          <svg
            width="14"
            height="14"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="2"
            strokeLinecap="round"
            strokeLinejoin="round"
            className={generating ? 'animate-spin-slow' : ''}
          >
            <path d="M21 12a9 9 0 1 1-3-6.7L21 8" />
            <path d="M21 3v5h-5" />
          </svg>
          {generating ? 'Regenerating…' : 'Regenerate'}
        </button>
      </div>

      <div className="flex-1 flex flex-col items-center justify-center px-6 pb-12 w-full max-w-3xl">
        <h2 className="font-serif text-3xl text-gray-800 tracking-tight mb-2">
          Your Widget
        </h2>

        {generating && (
          <div className="mt-10 flex flex-col items-center gap-3">
            <div className="w-6 h-6 border-2 border-gray-300 border-t-gray-600 rounded-full animate-spin-slow" />
            <p className="text-xs text-gray-400">Generating with real data…</p>
          </div>
        )}

        {!generating && generateError && (
          <div className="mt-10 flex flex-col items-center gap-3">
            <p className="text-sm text-red-500">{generateError}</p>
          </div>
        )}

        {!generating && !generateError && safeSvg && (
          <>
            {widgetStatus === 'building' && (
              <div className="mt-6 flex items-center gap-2 text-xs text-gray-500">
                <div className="w-3 h-3 border-2 border-gray-300 border-t-gray-600 rounded-full animate-spin-slow" />
                <span>Still building on the server — this page will update automatically when ready.</span>
                <button
                  onClick={onRefresh}
                  className="ml-2 px-2 py-1 rounded-md text-gray-600 hover:text-gray-900 hover:bg-gray-100 transition-colors"
                >
                  Check now
                </button>
              </div>
            )}
            <div className="w-full mt-6 rounded-2xl bg-white shadow-lg ring-1 ring-gray-200 p-6 flex justify-center">
              {/*
                Force the inline SVG to scale up to the card width. The
                composite is authored at 380px wide — without this the
                preview looked tiny on wide screens.
              */}
              <div
                className="w-full max-w-xl [&_svg]:w-full [&_svg]:h-auto"
                dangerouslySetInnerHTML={{ __html: safeSvg }}
              />
            </div>

            <div className="w-full mt-8">
              {noRepo === profileRepo && (
                <div className="mb-6 rounded-xl ring-1 ring-gray-200 bg-white p-4">
                  <p className="text-sm text-gray-700 mb-3">
                    {username} has no profile README yet. GitHub shows the README of the repo named <code className="text-gray-600">{username}/{username}</code> on your profile.
                  </p>
                  <div className="flex flex-col sm:flex-row gap-2">
                    <a href={createRepoUrl} target="_blank" rel="noopener noreferrer" className="flex-1 text-center py-2.5 px-3 rounded-lg bg-gray-800 text-white text-sm hover:bg-gray-700 transition-colors">
                      1. Create {username}/{username}
                    </a>
                    <a href={addReadmeUrl} target="_blank" rel="noopener noreferrer" className="flex-1 text-center py-2.5 px-3 rounded-lg bg-gray-800 text-white text-sm hover:bg-gray-700 transition-colors">
                      2. Add the card to its README
                    </a>
                  </div>
                  <p className="mt-2 text-xs text-gray-500">In step 1, leave "Add a README" unticked. Step 2 opens a README with this card already in it; commit it.</p>
                </div>
              )}
              <p className="text-xs uppercase tracking-wider text-gray-500 mb-2">Embed in your README</p>
              <div className="relative">
                <pre className="bg-gray-900 text-gray-100 text-xs p-4 pr-12 rounded-lg overflow-x-auto">
                  {embedSnippet}
                </pre>
                <button
                  onClick={copy}
                  title={copied ? 'Copied!' : 'Copy'}
                  className="absolute top-2 right-2 p-1.5 rounded-md text-gray-400 hover:text-gray-100 hover:bg-gray-800 transition-colors"
                >
                  {copied ? (
                    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                      <polyline points="20 6 9 17 4 12" />
                    </svg>
                  ) : (
                    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                      <rect x="9" y="9" width="13" height="13" rx="2" ry="2" />
                      <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
                    </svg>
                  )}
                </button>
              </div>
              {noRepo !== profileRepo && <p className="mt-3 text-xs text-gray-500">
                Paste it into <code className="text-gray-600">{username}/{username}</code>, the repo GitHub shows on your profile.{' '}
                <a href={editReadmeUrl} onClick={copy} target="_blank" rel="noopener noreferrer" className="text-gray-700 underline hover:text-gray-900">Copy &amp; open your README</a>
                {' \u00b7 '}
                <a href={createRepoUrl} target="_blank" rel="noopener noreferrer" className="text-gray-700 underline hover:text-gray-900">Create the repo</a>
              </p>}
              {otherCard && (
                <p className="mt-2 text-xs text-gray-600">
                  This README already shows a {otherCard} card. Replace that line with the one above to swap it for this card.
                </p>
              )}
            </div>
          </>
        )}
      </div>
    </div>
  )
}
