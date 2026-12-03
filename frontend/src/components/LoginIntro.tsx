/** What a visitor reads on the sign-in screen. It is public, so it only describes what the app really does. */

const FEATURES = [
  { title: "Talk to it", text: "Hold to talk or go hands-free, and hear the answer spoken back. Typing works too." },
  { title: "Show it things", text: "Take a photo to read a label, explain what's in front of you or scan a barcode." },
  { title: "Ask your documents", text: "Upload files and get answers that point to where they came from." },
  { title: "Get work done", text: "Once connected, it works with your email, social accounts, files, databases and business systems." },
  { title: "Create", text: "Make images and short videos from a description." },
];

const STEPS = [
  "Sign in. New here? Use the setup code or invite you were given.",
  "Open Settings and Connections to add the services you want to use.",
  "Talk, type or show it something. Not sure where to start? Ask “What can you do?”",
];

const STRENGTHS = [
  { title: "You stay in control", text: "Anything that sends, posts or changes data waits for your approval." },
  { title: "A record of actions", text: "What the assistant does for you is logged, so you can check it later." },
  { title: "Your choice of AI", text: "Use cloud providers or models running on your own hardware." },
  { title: "Built for teams", text: "Roles, spending limits and rules for handling sensitive information." },
];

const REPO_URL = "https://github.com/muthsun15git/EphimerAI";
const INSTALL = `git clone ${REPO_URL}.git
cd EphimerAI
./setup.sh`;

const headingCls = "font-mono text-xs tracking-widest text-cyan uppercase";

export default function LoginIntro() {
  return (
    <section aria-label="About this app" className="w-full max-w-sm space-y-6 lg:max-w-xl">
      <div className="space-y-2">
        <h2 className="text-2xl leading-tight font-semibold text-balance">An assistant you can talk to and show things to</h2>
        <p className="font-mono text-xs text-cyan">Powered by the EphimerAI Agentic Engine</p>
        <p className="text-sm leading-relaxed text-muted">
          Ask questions by voice, text or camera, and let it help with everyday work. It runs in your browser and can be installed on
          your phone.
        </p>
      </div>

      <div className="space-y-3">
        <h3 className={headingCls}>What you can do</h3>
        <ul className="grid gap-3 lg:grid-cols-2">
          {FEATURES.map((f) => (
            <li key={f.title} className="rounded-lg border border-line bg-charcoal p-3">
              <p className="text-sm font-medium">{f.title}</p>
              <p className="mt-1 text-xs leading-relaxed text-muted">{f.text}</p>
            </li>
          ))}
        </ul>
      </div>

      <div className="space-y-3">
        <h3 className={headingCls}>How to start</h3>
        <ol className="space-y-2">
          {STEPS.map((step, i) => (
            <li key={step} className="flex gap-3 text-sm leading-relaxed text-muted">
              <span className="font-mono text-cyan">{i + 1}</span>
              <span>{step}</span>
            </li>
          ))}
        </ol>
      </div>

      <div className="space-y-3">
        <h3 className={headingCls}>Why use it</h3>
        <dl className="grid gap-3 lg:grid-cols-2">
          {STRENGTHS.map((s) => (
            <div key={s.title}>
              <dt className="text-sm font-medium">{s.title}</dt>
              <dd className="mt-1 text-xs leading-relaxed text-muted">{s.text}</dd>
            </div>
          ))}
        </dl>
      </div>

      <div className="space-y-3">
        <h3 className={headingCls}>Run it yourself</h3>
        <p className="text-sm leading-relaxed text-muted">
          You can download it from GitHub and install it on your own computer or server. You need Docker (recommended), or Python 3.12+
          with Node.js 20+.
        </p>
        <pre className="whitespace-pre-wrap break-all rounded-lg border border-line bg-charcoal p-3 font-mono text-xs leading-relaxed">{INSTALL}</pre>
        <p className="text-xs leading-relaxed text-muted">
          On Windows, run <code className="font-mono">setup.bat</code> instead of the last line. A new installation starts empty: you add
          your own AI provider keys or local models.{" "}
          <a href={REPO_URL} target="_blank" rel="noreferrer" className="text-cyan underline">
            Full instructions on GitHub
          </a>
        </p>
      </div>
    </section>
  );
}
