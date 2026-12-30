"use client";

import { ShieldCheck } from "lucide-react";
import { Modal } from "./Modal";
import { SignInForm } from "./SignInForm";

export function AuthModal({ onClose }: { onClose: () => void }) {
  return (
    <Modal title="Admin sign in" icon={<ShieldCheck size={18} color="var(--cyan)" />} onClose={onClose} maxWidth={420}>
      <SignInForm onSuccess={onClose} />
    </Modal>
  );
}
