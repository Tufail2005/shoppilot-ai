"use client";

import { Eye, EyeOff } from "lucide-react";
import { useState, type ComponentProps } from "react";

import styles from "./auth-form.module.css";

export function PasswordInput(props: Pick<ComponentProps<"input">, "autoComplete" | "placeholder" | "value" | "onChange" | "minLength" | "disabled" | "aria-describedby">) {
  const [visible, setVisible] = useState(false);
  const Icon = visible ? EyeOff : Eye;

  return (
    <div className="relative">
      <input {...props} id="password" name="password" type={visible ? "text" : "password"} required className={`${styles.input} pr-12!`} />
      <button type="button" onClick={() => setVisible((previous) => !previous)} aria-controls="password"
        aria-label={visible ? "Hide password" : "Show password"} disabled={props.disabled}
        className="absolute inset-y-0 right-0 grid w-11 place-items-center rounded-md text-slate-500 hover:text-slate-950">
        <Icon size={18} aria-hidden />
      </button>
    </div>
  );
}
