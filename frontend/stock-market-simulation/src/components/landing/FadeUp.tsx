'use client';

import type { ReactNode } from 'react';
import { motion, type Transition } from 'motion/react';

/** Scroll entrance shared by every landing section below the hero. */
export const SECTION_EASE: Transition = { duration: 0.55, ease: [0.22, 1, 0.36, 1] };

/** Fades its content up 24px the first time a fifth of it scrolls into view. */
export function FadeUp({ children, className, delay = 0 }: { children: ReactNode; className?: string; delay?: number }) {
  return (
    <motion.div
      className={className}
      initial={{ opacity: 0, y: 24 }}
      whileInView={{ opacity: 1, y: 0 }}
      viewport={{ once: true, amount: 0.2 }}
      transition={{ ...SECTION_EASE, delay }}
    >
      {children}
    </motion.div>
  );
}
