import { useEffect, useState, type FormEvent } from 'react';
import { BrandLogo } from './BrandLogo';

type PasswordChallenge = { session: string; username: string };

function AirsidePreview() {
  return <aside className="sign-in-preview" aria-labelledby="airside-preview-title">
    <div className="sign-in-preview-inner">
      <header>
        <h2 id="airside-preview-title">From baggage handling to aircraft stand</h2>
        <p>Follow a tug carrying a unit load device across the apron.</p>
      </header>
      <div className="sign-in-apron" aria-hidden="true">
        <div className="sign-in-aircraft" />
        <div className="sign-in-cargo-bay" />
        <div className="sign-in-route-line" />
        <div className="sign-in-route-end sign-in-route-start" />
        <div className="sign-in-route-end sign-in-route-destination" />
        <div className="sign-in-uld sign-in-uld-pickup" />
        <div className="sign-in-uld sign-in-uld-delivered" />
        <div className="sign-in-tug">
          <i className="sign-in-uld sign-in-uld-carried" />
          <i className="sign-in-tug-body"><b /></i>
        </div>
      </div>
    </div>
  </aside>;
}

export function SignIn() {
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [challenge, setChallenge] = useState<PasswordChallenge>();
  const changing = Boolean(challenge);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setError('');
    try {
      const configResponse = await fetch('/auth/config');
      if (!configResponse.ok) throw new Error('Sign-in is temporarily unavailable.');
      const config = await configResponse.json();
      const operation = challenge ? 'RespondToAuthChallenge' : 'InitiateAuth';
      const params = challenge ? {
        ChallengeName: 'NEW_PASSWORD_REQUIRED',
        Session: challenge.session,
        ChallengeResponses: { USERNAME: challenge.username, NEW_PASSWORD: password },
      } : {
        AuthFlow: 'USER_PASSWORD_AUTH',
        AuthParameters: { USERNAME: email.trim(), PASSWORD: password },
      };
      const cognitoResponse = await fetch(config.endpoint, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/x-amz-json-1.1',
          'X-Amz-Target': `AWSCognitoIdentityProviderService.${operation}`,
        },
        body: JSON.stringify({ ClientId: config.client_id, ...params }),
      });
      const auth = await cognitoResponse.json();
      if (!cognitoResponse.ok) {
        const code = String(auth.__type ?? '').split('#').at(-1);
        if (code === 'NotAuthorizedException' && challenge) {
          setChallenge(undefined);
          setError('Password change expired. Sign in again.');
        } else if (['NotAuthorizedException', 'UserNotFoundException', 'UserNotConfirmedException'].includes(code ?? '')) {
          setError('Email or password is incorrect.');
        } else if (code === 'InvalidPasswordException' || code === 'PasswordHistoryPolicyViolationException') {
          setError('Choose a different password with at least 8 characters, including uppercase and lowercase letters, a number and a symbol.');
        } else if (cognitoResponse.status === 429 || code === 'TooManyRequestsException') {
          setError('Too many attempts. Try again shortly.');
        } else {
          setError('Sign-in is temporarily unavailable. Try again.');
        }
        return;
      }
      if (!challenge && auth.ChallengeName === 'NEW_PASSWORD_REQUIRED' && auth.Session) {
        setChallenge({ session: auth.Session, username: auth.ChallengeParameters?.USER_ID_FOR_SRP || email.trim() });
        return;
      }
      const idToken = auth.AuthenticationResult?.IdToken;
      if (!idToken) {
        setError('Sign-in could not be completed. Contact your administrator if this continues.');
        return;
      }
      const response = await fetch('/auth/signin', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id_token: idToken }),
      });
      const result = await response.json();
      if (!response.ok) {
        setChallenge(undefined);
        setError(result.error ?? 'Sign-in failed. Try again.');
      } else if (result.destination === '/' || result.destination === '/admin') {
        window.location.assign(result.destination);
      } else {
        setError('Sign-in failed. Try again.');
      }
    } catch {
      setError('Could not reach TROLVYN. Try again.');
    } finally {
      setPassword('');
      setBusy(false);
    }
  }

  return <main className="sign-in-page">
    <section className="sign-in-panel" aria-labelledby="sign-in-title">
      <BrandLogo />
      <h1 id="sign-in-title">{changing ? 'Set a new password' : 'Sign in to TROLVYN'}</h1>
      <form onSubmit={submit} className="sign-in-form">
        <label>Email
          <input type="email" name="username" autoComplete="username" required maxLength={254}
            readOnly={changing || busy} value={email} onChange={event => setEmail(event.target.value)} />
        </label>
        <label>{changing ? 'New password' : 'Password'}
          <input type="password" name="password" autoComplete={changing ? 'new-password' : 'current-password'}
            required minLength={changing ? 8 : undefined} maxLength={256} readOnly={busy}
            value={password} onChange={event => setPassword(event.target.value)} />
        </label>
        {error && <p role="alert">{error}</p>}
        <button className="primary-action" type="submit" disabled={busy}>
          {busy ? 'Signing in…' : changing ? 'Set password and sign in' : 'Sign in'}
        </button>
        {changing && <button type="button" disabled={busy} onClick={() => {
          setChallenge(undefined);
          setPassword('');
          setError('');
        }}>Back to sign in</button>}
      </form>
    </section>
    <AirsidePreview />
  </main>;
}

type Member = { username: string; email: string; enabled: boolean; role: 'Admin' | 'Operator' };

export function Members() {
  const [members, setMembers] = useState<Member[]>([]);
  const [email, setEmail] = useState('');
  const [temporary, setTemporary] = useState<{email: string; temporary_password: string}>();
  const [removing, setRemoving] = useState<Member>();
  const [error, setError] = useState('');
  const [working, setWorking] = useState(false);
  async function load() {
    const result = await fetch('/api/admin/members');
    const data = await result.json();
    if (!result.ok) throw new Error(data.error);
    setMembers(data.members);
  }
  useEffect(() => { void load().catch(failure => setError(failure.message)); }, []);

  async function update(body: { action: 'add'; email: string } | { action: 'remove'; username: string }) {
    setWorking(true);
    setError('');
    try {
      const response = await fetch('/api/admin/members', {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error);
      if (body.action === 'add') {
        setTemporary(result);
        setEmail('');
      } else setRemoving(undefined);
      await load();
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Unable to update members.');
    } finally { setWorking(false); }
  }

  function add(event: FormEvent) {
    event.preventDefault();
    void update({action:'add',email:email.trim()});
  }
  return <section className="workspace-card member-panel" aria-labelledby="members-title">
    <h2 id="members-title">Member access</h2>
    <form onSubmit={add}>
      <label>Operator email<input type="email" required maxLength={254} value={email} onChange={event => setEmail(event.target.value)}/></label>
      <button className="primary-action" disabled={working}>Add operator</button>
    </form>
    {error && <p role="alert">{error}</p>}
    {temporary && <div className="member-password" role="status">
      <p>Temporary password for <strong>{temporary.email}</strong></p>
      <code>{temporary.temporary_password}</code>
      <p>Share it privately. The operator will set a new password on first sign-in.</p>
      <button type="button" className="secondary-action" onClick={() => setTemporary(undefined)}>Dismiss password</button>
    </div>}
    <ul className="member-list">{members.map(member => <li key={member.username}>
      <div><strong>{member.email}</strong><small>{member.role} · {member.enabled ? 'Enabled' : 'Access removed'}</small></div>
      {member.role === 'Operator' && member.enabled && <button type="button" className="secondary-action"
        disabled={working} onClick={() => setRemoving(member)}>Remove access</button>}
    </li>)}</ul>
    {removing && <div className="member-password">
      <p>Remove dashboard access for <strong>{removing.email}</strong>?</p>
      <button type="button" className="secondary-action" disabled={working} onClick={() => setRemoving(undefined)}>Keep access</button>{' '}
      <button type="button" className="primary-action" disabled={working}
        onClick={() => void update({action:'remove',username:removing.username})}>Confirm removal</button>
    </div>}
  </section>;
}
