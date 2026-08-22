import { useState } from 'react'

type Props = {
  onSearch: (username: string) => void
}

// A real card served by the live API, so the landing page shows the actual
// product, not a mockup. The frame below has a fixed height so a slow or
// failed load never reflows the page or pushes the input out of view.
const EXAMPLE_URL = 'https://gh-stats.com/api/shaymanor'

export function SearchScreen({ onSearch }: Props) {
  const [value, setValue] = useState('')
  const [exampleFailed, setExampleFailed] = useState(false)

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault()
    const trimmed = value.trim()
    if (trimmed) onSearch(trimmed)
  }

  return (
    <div className="min-h-screen flex items-start md:items-center justify-center px-6 py-12 animate-fade-in-up">
      <div className="w-full max-w-4xl grid gap-10 md:grid-cols-2 md:items-center">
        <div className="w-full max-w-md mx-auto md:mx-0 text-center md:text-left">
          <h1 className="font-serif text-4xl md:text-5xl text-gray-800 tracking-tight mb-3">
            GitHub Stats
          </h1>
          <p className="text-sm text-gray-500 leading-relaxed mb-8">
            One image for your profile README: your score, contribution timeline,
            top collaborators, language breakdown, commit streaks and auto-awarded tags.
          </p>
          <form onSubmit={handleSubmit} className="flex gap-2">
            <input
              type="text"
              value={value}
              onChange={e => setValue(e.target.value)}
              placeholder="Enter GitHub username..."
              autoFocus
              className="flex-1 min-w-0 px-4 py-3 rounded-xl border border-gray-200 bg-white text-sm text-gray-800 placeholder:text-gray-300 focus:outline-none focus:ring-1 focus:ring-gray-300 transition-colors"
            />
            <button
              type="submit"
              disabled={!value.trim()}
              className="px-6 py-3 rounded-xl bg-gray-800 text-white text-sm font-medium hover:bg-gray-700 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
            >
              Go
            </button>
          </form>
          <p className="mt-3 text-xs text-gray-400">
            Five themes · one line of markdown · no signup
          </p>
        </div>

        <div className="w-full max-w-[420px] mx-auto md:mx-0">
          <div className="relative h-[300px] md:h-[420px] overflow-hidden rounded-2xl border border-gray-200 bg-white">
            {exampleFailed ? (
              <p className="absolute inset-0 flex items-center justify-center text-xs text-gray-400">
                Example card unavailable
              </p>
            ) : (
              <img
                src={EXAMPLE_URL}
                width={420}
                height={1196}
                alt="Example stats card"
                onError={() => setExampleFailed(true)}
                className="block w-full"
              />
            )}
            <div className="pointer-events-none absolute inset-x-0 bottom-0 h-14 md:h-16 bg-gradient-to-t from-gray-50 to-transparent" />
          </div>
          <p className="mt-3 text-center md:text-left font-mono text-[11px] text-gray-400 truncate">
            gh-stats.com/api/shaymanor
          </p>
        </div>
      </div>
    </div>
  )
}
