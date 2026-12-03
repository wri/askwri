import '@testing-library/jest-dom'
import structuredClonePolyfill from '@ungap/structured-clone'

if (typeof global.structuredClone !== 'function') {
  global.structuredClone = structuredClonePolyfill
}

// jsdom's `window.queueMicrotask` re-reports a thrown error through
// `reportException(window, e, window.location.href)`. Once a test has torn the
// document down, reading `window.location` throws
// `TypeError: Cannot read properties of null (reading '_location')` from inside
// jsdom itself, which escapes as an uncaught exception and kills the whole Jest
// worker — the run dies with no failing test to point at.
//
// @zag-js 1.47.0 (pulled in by @ark-ui/react 5.40.0 / @chakra-ui/react 3.38.0)
// queues its MutationObserver callback errors through `queueMicrotask`, so a
// dialog/checkbox observer firing after unmount takes the worker down.
//
// Only the post-teardown case is contained. jsdom's `close()` does
// `delete this._document`, and the `document` getter reads `_document`, so a
// null `window.document` is the teardown signal. Anything thrown while the
// window is still live is rethrown, so a real async failure in application code
// still fails the test instead of being swallowed.
//
// The contained error is still reported, to stderr rather than through
// `console`. It fires after the test has finished, and a `console` call then is
// itself a Jest failure ("Cannot log after tests are done"), whereas a direct
// stderr write is not intercepted. So a genuine post-teardown bug stays visible
// in the log instead of vanishing.
const originalQueueMicrotask =
  typeof window !== 'undefined'
    ? window.queueMicrotask?.bind(window)
    : undefined
if (originalQueueMicrotask) {
  window.queueMicrotask = (callback) => {
    originalQueueMicrotask(() => {
      try {
        callback()
      } catch (error) {
        if (window.document == null) {
          // Window torn down; see above. Report without failing the run.
          process.stderr.write(
            `[jest.setup] contained post-teardown microtask error: ${
              error?.stack ?? error
            }\n`,
          )
          return
        }
        throw error
      }
    })
  }
}
