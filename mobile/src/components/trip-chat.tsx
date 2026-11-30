import Ionicons from '@expo/vector-icons/Ionicons';
import { useRef, useState } from 'react';
import {
  ActivityIndicator,
  KeyboardAvoidingView,
  Modal,
  Platform,
  Pressable,
  ScrollView,
  type ScrollViewInstance,
  StyleSheet,
  View,
} from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { TextInput } from '@/components/text';
import { ThemedText } from '@/components/themed-text';
import { Brand, Spacing } from '@/constants/theme';
import { useTheme } from '@/hooks/use-theme';
import {
  sendTripMessage,
  type TripDraft,
  type TripMessage,
} from '@/services/server';
import { useVoicePlan, voiceAvailable } from '@/services/voice';
import { formatClock } from '@/utils/time';

const GREETING =
  'Tell me your plan, like “First date tonight at a bar downtown”. I’ll ask what’s missing.';

/**
 * The trip assistant: plan a session by chatting. The server's AI asks
 * what's missing and fills a draft (where you're going, when you'll be
 * back). It never starts the session: "Use these details" fills in Start
 * Session for you to check and start.
 */
export function TripChat({
  visible,
  firstMessage,
  onClose,
  onUse,
}: {
  visible: boolean;
  // Already typed in the plan box: sent as your first message.
  firstMessage?: string;
  onClose: () => void;
  onUse: (draft: TripDraft) => void;
}) {
  const theme = useTheme();
  const insets = useSafeAreaInsets();
  const [messages, setMessages] = useState<TripMessage[]>([]);
  const [draft, setDraft] = useState<TripDraft>({ destination: null, returnBy: null });
  const [options, setOptions] = useState<string[]>([]);
  const [done, setDone] = useState(false);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [input, setInput] = useState('');
  const scroll = useRef<ScrollViewInstance>(null);
  const sentFirst = useRef(false);

  async function send(raw: string) {
    const text = raw.trim().slice(0, 300);
    if (!text || busy) return;
    const next: TripMessage[] = [...messages, { role: 'user', text }];
    setMessages(next);
    setInput('');
    setOptions([]);
    setProblem(null);
    setBusy(true);
    // The server only needs the latest part of a long chat.
    const result = await sendTripMessage(next.slice(-23), draft);
    setBusy(false);
    if (!result.ok) {
      // Put the message back, so you can send it again.
      setMessages(messages);
      setInput(text);
      setProblem(result.error);
      return;
    }
    setMessages([...next, { role: 'assistant', text: result.reply }]);
    setDraft(result.draft);
    setOptions(result.options);
    setDone(result.done);
  }

  const voice = useVoicePlan({
    onWords: setInput,
    onDone: send,
    onProblem: setProblem,
  });
  const listening = voice.state !== 'idle';

  // Opening with a plan already typed: send it straight away.
  function handleShow() {
    if (firstMessage?.trim() && !sentFirst.current) {
      sentFirst.current = true;
      send(firstMessage);
    }
  }

  function startOver() {
    setMessages([]);
    setDraft({ destination: null, returnBy: null });
    setOptions([]);
    setDone(false);
    setProblem(null);
  }

  const bubble = (role: TripMessage['role']) => [
    styles.bubble,
    role === 'user'
      ? [styles.mine, { backgroundColor: Brand.green }]
      : [styles.theirs, { backgroundColor: theme.backgroundElement, borderColor: theme.border }],
  ];

  return (
    <Modal
      visible={visible}
      animationType="slide"
      presentationStyle="pageSheet"
      onShow={handleShow}
      onRequestClose={onClose}>
      <KeyboardAvoidingView
        behavior={Platform.OS === 'ios' ? 'padding' : undefined}
        style={[styles.page, { backgroundColor: theme.background, paddingBottom: insets.bottom }]}>
        <View style={[styles.header, { borderColor: theme.border }]}>
          <Pressable onPress={onClose} accessibilityRole="button" hitSlop={Spacing.two}>
            <ThemedText themeColor="textSecondary">Close</ThemedText>
          </Pressable>
          <ThemedText type="smallBold" style={styles.title}>
            Plan with assistant
          </ThemedText>
          <Pressable
            onPress={startOver}
            disabled={busy || messages.length === 0}
            accessibilityRole="button"
            hitSlop={Spacing.two}>
            <ThemedText
              style={{ color: busy || messages.length === 0 ? theme.textSecondary : Brand.green }}>
              Restart
            </ThemedText>
          </Pressable>
        </View>

        {/* What the assistant has so far. */}
        <View style={[styles.draft, { backgroundColor: theme.backgroundSelected }]}>
          <View style={styles.draftRow}>
            <Ionicons name="location-outline" size={18} color={theme.text} />
            <ThemedText type="small">{draft.destination ?? 'Where: not yet'}</ThemedText>
          </View>
          <View style={styles.draftRow}>
            <Ionicons name="time-outline" size={18} color={theme.text} />
            <ThemedText type="small">
              {draft.returnBy ? `Back by ${formatClock(draft.returnBy)}` : 'Back by: not yet'}
            </ThemedText>
          </View>
        </View>

        <ScrollView
          ref={scroll}
          style={styles.list}
          contentContainerStyle={styles.listContent}
          onContentSizeChange={() => scroll.current?.scrollToEnd({ animated: true })}
          keyboardShouldPersistTaps="handled">
          <View style={bubble('assistant')}>
            <ThemedText>{GREETING}</ThemedText>
          </View>
          {messages.map((message, i) => (
            <View key={i} style={bubble(message.role)}>
              <ThemedText style={message.role === 'user' ? { color: Brand.onColor } : undefined}>
                {message.text}
              </ThemedText>
            </View>
          ))}
          {busy && (
            <View style={[bubble('assistant'), styles.thinking]}>
              <ActivityIndicator size="small" color={Brand.green} />
              <ThemedText type="small" themeColor="textSecondary">
                Thinking… on a laptop this can take up to a minute.
              </ThemedText>
            </View>
          )}
          {problem && (
            <ThemedText type="small" style={{ color: Brand.red }}>
              {problem}
            </ThemedText>
          )}
          {!busy && options.length > 0 && (
            <View style={styles.options}>
              {options.map((option) => (
                <Pressable
                  key={option}
                  onPress={() => send(option)}
                  accessibilityRole="button"
                  style={[styles.option, { borderColor: Brand.green }]}>
                  <ThemedText type="smallBold" style={{ color: Brand.green }}>
                    {option}
                  </ThemedText>
                </Pressable>
              ))}
            </View>
          )}
        </ScrollView>

        {done ? (
          <Pressable
            onPress={() => onUse(draft)}
            accessibilityRole="button"
            style={[styles.useButton, { backgroundColor: Brand.green }]}>
            <Ionicons name="checkmark" size={20} color={Brand.onColor} />
            <ThemedText type="smallBold" style={{ color: Brand.onColor }}>
              Use these details
            </ThemedText>
          </Pressable>
        ) : (
          <View style={[styles.inputRow, { borderColor: theme.border }]}>
            <TextInput
              value={input}
              onChangeText={setInput}
              placeholder={listening ? 'Listening…' : 'Type your answer'}
              placeholderTextColor={theme.textSecondary}
              maxLength={300}
              editable={!busy && !listening}
              returnKeyType="send"
              onSubmitEditing={() => send(input)}
              accessibilityLabel="Your message to the trip assistant"
              style={[
                styles.input,
                { color: theme.text, backgroundColor: theme.backgroundElement },
              ]}
            />
            {voiceAvailable && (
              <Pressable
                onPress={listening ? voice.stop : voice.start}
                disabled={busy || voice.state === 'starting'}
                accessibilityRole="button"
                accessibilityLabel={listening ? 'Stop listening' : 'Say your answer'}
                style={[
                  styles.round,
                  listening ? { backgroundColor: Brand.red } : { borderColor: Brand.green, borderWidth: 1.5 },
                ]}>
                <Ionicons
                  name={listening ? 'stop' : 'mic'}
                  size={20}
                  color={listening ? Brand.onColor : Brand.green}
                />
              </Pressable>
            )}
            <Pressable
              onPress={() => send(input)}
              disabled={busy || !input.trim()}
              accessibilityRole="button"
              accessibilityLabel="Send"
              style={[
                styles.round,
                { backgroundColor: Brand.green },
                (busy || !input.trim()) && styles.dimmed,
              ]}>
              <Ionicons name="arrow-up" size={20} color={Brand.onColor} />
            </Pressable>
          </View>
        )}
      </KeyboardAvoidingView>
    </Modal>
  );
}

const styles = StyleSheet.create({
  page: {
    flex: 1,
  },
  header: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    paddingHorizontal: Spacing.four,
    paddingVertical: Spacing.three,
    borderBottomWidth: 1,
  },
  title: {
    fontSize: 18,
  },
  draft: {
    margin: Spacing.three,
    marginBottom: 0,
    borderRadius: 16,
    padding: Spacing.three,
    gap: Spacing.one,
  },
  draftRow: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: Spacing.two,
  },
  list: {
    flex: 1,
  },
  listContent: {
    padding: Spacing.three,
    gap: Spacing.two,
  },
  bubble: {
    maxWidth: '85%',
    borderRadius: 18,
    paddingHorizontal: Spacing.three,
    paddingVertical: Spacing.two,
  },
  mine: {
    alignSelf: 'flex-end',
  },
  theirs: {
    alignSelf: 'flex-start',
    borderWidth: 1,
  },
  thinking: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: Spacing.two,
  },
  options: {
    flexDirection: 'row',
    flexWrap: 'wrap',
    gap: Spacing.two,
  },
  option: {
    borderRadius: 999,
    borderWidth: 1.5,
    paddingHorizontal: Spacing.three,
    paddingVertical: Spacing.two,
  },
  inputRow: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: Spacing.two,
    padding: Spacing.three,
    borderTopWidth: 1,
  },
  input: {
    flex: 1,
    fontSize: 17,
    borderRadius: 999,
    paddingHorizontal: Spacing.four,
    paddingVertical: Spacing.two,
    minHeight: 44,
  },
  round: {
    width: 44,
    height: 44,
    borderRadius: 22,
    alignItems: 'center',
    justifyContent: 'center',
  },
  dimmed: {
    opacity: 0.4,
  },
  useButton: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'center',
    gap: Spacing.two,
    margin: Spacing.three,
    borderRadius: 999,
    paddingVertical: Spacing.three,
  },
});
