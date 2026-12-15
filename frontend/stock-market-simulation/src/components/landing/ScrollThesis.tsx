'use client';

import { useRef } from 'react';
import { motion, useScroll, useTransform, type MotionValue } from 'motion/react';

const THESIS = 'Test every thesis against live market volatility before risking a single dollar.';

/** A short statement that lights up word by word (opacity 0.18 to 1) as it scrolls through the viewport. */
export function ScrollThesis({ id }: { id?: string }) {
  const ref = useRef<HTMLParagraphElement>(null);
  const { scrollYProgress } = useScroll({ target: ref, offset: ['start 0.85', 'end 0.45'] });
  const words = THESIS.split(' ');

  return (
    <section id={id} className="scroll-mt-20 border-t border-line px-5 py-28 lg:px-10 lg:py-44">
      <p ref={ref} aria-label={THESIS} className="mx-auto max-w-[1100px] font-display text-[clamp(32px,4.6vw,68px)] leading-[1.12] tracking-[-0.02em] text-ink">
        {words.map((word, i) => (
          <Word key={i} progress={scrollYProgress} range={[i / words.length, (i + 1) / words.length]}>
            {word}
          </Word>
        ))}
      </p>
    </section>
  );
}

function Word({ children, progress, range }: { children: string; progress: MotionValue<number>; range: [number, number] }) {
  const opacity = useTransform(progress, range, [0.18, 1]);
  return (
    <motion.span aria-hidden style={{ opacity }} className="mr-[0.25em] inline-block">
      {children}
    </motion.span>
  );
}
