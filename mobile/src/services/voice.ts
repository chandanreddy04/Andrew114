/**
 * Saying your plan out loud on Start Session, using the phone's own speech
 * recognition. The words only fill the plan box: the same Plan reader then
 * reads them, and nothing starts until you tap Start.
 *
 * The speech module is native code, so it's only in builds made after it was
 * added (a development or EAS build), not in Expo Go or the web preview.
 * There, `voiceAvailable` is false and the screen shows the keyboard-mic tip.
 */

import { requireOptionalNativeModule } from 'expo';
import type {
  ExpoSpeechRecognitionErrorEvent,
  ExpoSpeechRecognitionOptions,
  ExpoSpeechRecognitionResultEvent,
} from 'expo-speech-recognition';
import { useEffect, useRef, useState } from 'react';
import { AppState, Platform } from 'react-native';

type Events = {
  result: ExpoSpeechRecognitionResultEvent;
  error: ExpoSpeechRecognitionErrorEvent;
  end: null;
};

// The parts of the native module used here.
type SpeechModule = {
  start(options: ExpoSpeechRecognitionOptions): void;
  stop(): void;
  abort(): void;
  requestPermissionsAsync(): Promise<{ granted: boolean }>;
  isRecognitionAvailable(): boolean;
  supportsOnDeviceRecognition(): boolean;
  addListener<K extends keyof Events>(
    name: K,
    listener: (event: Events[K]) => void,
  ): { remove(): void };
};

// Null in Expo Go and on the web, where the native code isn't there.
const speech =
  Platform.OS === 'web' ? null : requireOptionalNativeModule<SpeechModule>('ExpoSpeechRecognition');

export const voiceAvailable = speech !== null;

// The phone has one recognizer, but several boxes can listen (the plan box
// and the trip assistant): only the one that started it gets the words.
let owner: symbol | null = null;

// Stop listening after this long, even if the phone still hears noise.
const MAX_LISTEN_MS = 20 * 1000;

// Phrases plans use, so times are spelled the way the reader expects.
const PLAN_PHRASES = ['back by', 'home by', 'back at', 'a.m.', 'p.m.', 'tonight', 'tomorrow'];

export type VoiceState = 'idle' | 'starting' | 'listening';

function problemFor(error: ExpoSpeechRecognitionErrorEvent['error']): string | null {
  switch (error) {
    case 'aborted':
      return null; // stopped on purpose
    case 'no-speech':
    case 'speech-timeout':
      return 'Didn’t catch that. Tap the mic and try again.';
    case 'not-allowed':
      return 'The microphone isn’t allowed. You can allow it for Androyit in your phone’s Settings, or type your plan.';
    case 'network':
      return 'Voice needs an internet connection right now. Type your plan instead.';
    case 'language-not-supported':
    case 'service-not-allowed':
      return 'Voice isn’t available on this phone. Type your plan instead.';
    case 'busy':
      return 'The microphone is busy. Try again in a moment.';
    case 'interrupted':
      return 'Listening stopped. Tap the mic to try again.';
    default:
      return 'Couldn’t hear your plan. Try again, or type it.';
  }
}

/**
 * Listen for one spoken plan.
 * - `onWords(text)` while you speak, so the words show up in the box.
 * - `onDone(text)` once, with the final words, when you stop talking (or
 *   tap again, or after 20 s). Not called if nothing was heard.
 * - `onProblem(message)` if it couldn't listen.
 */
export function useVoicePlan(handlers: {
  onWords: (text: string) => void;
  onDone: (text: string) => void;
  onProblem: (message: string) => void;
}) {
  const [state, setState] = useState<VoiceState>('idle');
  // Always the latest handlers, for the native listeners added once below.
  const latest = useRef(handlers);
  useEffect(() => {
    latest.current = handlers;
  });
  const heard = useRef('');
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const me = useRef(Symbol('voice'));

  useEffect(() => {
    if (!speech) return;
    const id = me.current;
    const mine = () => owner === id;
    const clearTimer = () => {
      if (timer.current) clearTimeout(timer.current);
      timer.current = null;
    };
    const subscriptions = [
      speech.addListener('result', (event) => {
        if (!mine()) return;
        const text = event.results[0]?.transcript?.trim() ?? '';
        if (!text) return;
        heard.current = text;
        latest.current.onWords(text);
      }),
      speech.addListener('error', (event) => {
        if (!mine()) return;
        const message = problemFor(event.error);
        // An error after some words (e.g. a call came in): keep the words.
        if (message && !heard.current) latest.current.onProblem(message);
      }),
      speech.addListener('end', () => {
        if (!mine()) return;
        owner = null;
        clearTimer();
        setState('idle');
        const text = heard.current;
        heard.current = '';
        if (text) latest.current.onDone(text);
      }),
    ];
    // Stop (keeping what was heard) if the app goes to the background.
    const appState = AppState.addEventListener('change', (next) => {
      if (next !== 'active' && mine()) speech.stop();
    });
    return () => {
      clearTimer();
      subscriptions.forEach((subscription) => subscription.remove());
      appState.remove();
      if (mine()) {
        owner = null;
        speech.abort(); // leaving the screen: stop listening, ignore the words
      }
    };
  }, []);

  async function start() {
    if (!speech || state !== 'idle' || owner !== null) return;
    owner = me.current;
    setState('starting');
    const giveUp = (problem: Parameters<typeof problemFor>[0]) => {
      owner = null;
      setState('idle');
      latest.current.onProblem(problemFor(problem)!);
    };
    const { granted } = await speech.requestPermissionsAsync().catch(() => ({ granted: false }));
    if (!granted) return giveUp('not-allowed');
    if (!speech.isRecognitionAvailable()) return giveUp('service-not-allowed');
    heard.current = '';
    try {
      speech.start({
        lang: 'en-US',
        interimResults: true,
        continuous: false, // stops by itself when you stop talking
        maxAlternatives: 1,
        contextualStrings: PLAN_PHRASES,
        // iPhones that can keep the audio on the phone do. Android's own
        // on-device model is often not downloaded, so there it's the phone's
        // default speech service.
        requiresOnDeviceRecognition: Platform.OS === 'ios' && speech.supportsOnDeviceRecognition(),
        iosTaskHint: 'dictation',
        androidIntentOptions: {
          // Wait for a short pause in speech ("back by... eleven") before ending.
          EXTRA_SPEECH_INPUT_COMPLETE_SILENCE_LENGTH_MILLIS: 2000,
        },
      });
    } catch {
      return giveUp('unknown');
    }
    setState('listening');
    timer.current = setTimeout(() => speech.stop(), MAX_LISTEN_MS);
  }

  // Stop now and use what was heard so far.
  function stop() {
    if (owner === me.current) speech?.stop();
  }

  return { state, start, stop };
}
