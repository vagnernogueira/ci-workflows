"""Política de referências de ci-workflows na frota. Usa apenas a biblioteca padrão.

A política vem de fleet.workflow: um alvo aprovado e versões anteriores aceitas até um prazo UTC.
load valida a configuração e classify ou check_refs classificam as referências dos consumidores.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import re

SHA = re.compile(r'[0-9a-f]{40}')
LABEL = re.compile(r'[A-Za-z0-9][A-Za-z0-9._+-]{0,63}')
UTC = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|\+00:00)')
CODES = {
    'PIN_ACCEPTED': 'warning',
    'PIN_EXPIRED': 'failure',
    'PIN_UNKNOWN': 'failure',
    'PIN_DIVERGENT': 'failure',
}


class PolicyError(ValueError):
    """Configuração fleet.workflow ausente ou inválida."""


@dataclass(frozen=True)
class Pin:
    sha: str
    version: str
    until: datetime | None = None


@dataclass(frozen=True)
class Policy:
    target: Pin
    accepted: tuple = ()

    def summary(self, now=None):
        now = utc(now)
        return {'target': {'sha': self.target.sha, 'version': self.target.version},
                'accepted': [{'sha': p.sha, 'version': p.version, 'until': iso(p.until),
                              'expired': now >= p.until} for p in self.accepted]}


@dataclass(frozen=True)
class Classification:
    ref: str
    status: str
    code: str | None
    severity: str
    version: str | None = None
    until: datetime | None = None


def utc(now=None):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError('Use um horário com fuso')
    return now.astimezone(timezone.utc)


def iso(moment):
    return moment.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def parse_utc(value, field='until'):
    if not isinstance(value, str) or not UTC.fullmatch(value):
        raise PolicyError(f'{field} deve ser ISO 8601 em UTC, como 2027-01-31T00:00:00Z')
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError as error:
        raise PolicyError(f'{field} inválido: {value}') from error


def _pin(raw, field, deadline):
    keys = {'sha', 'version', 'until'} if deadline else {'sha', 'version'}
    if not isinstance(raw, dict) or set(raw) != keys:
        raise PolicyError(f'{field} deve ter exatamente ' + ', '.join(sorted(keys)))
    if not isinstance(raw['sha'], str) or not SHA.fullmatch(raw['sha']):
        raise PolicyError(f'{field}.sha deve ser um SHA completo com 40 dígitos hexadecimais minúsculos')
    if not isinstance(raw['version'], str) or not LABEL.fullmatch(raw['version']):
        raise PolicyError(f'{field}.version deve ser um rótulo como legacy ou v1.0.0')
    return Pin(raw['sha'], raw['version'], parse_utc(raw['until'], field + '.until') if deadline else None)


def load(raw):
    """Valida o conteúdo de fleet.workflow e devolve a Policy. Erros levantam PolicyError."""
    if raw is None:
        raise PolicyError('fleet.workflow ausente: defina target {sha, version} e accepted')
    if not isinstance(raw, dict) or 'target' not in raw or not set(raw) <= {'target', 'accepted'}:
        raise PolicyError('fleet.workflow deve conter target e, opcionalmente, accepted')
    if not isinstance(raw.get('accepted', []), list):
        raise PolicyError('workflow.accepted deve ser uma lista')
    target = _pin(raw['target'], 'workflow.target', False)
    accepted = tuple(_pin(item, f'workflow.accepted[{i}]', True)
                     for i, item in enumerate(raw.get('accepted', [])))
    for field in ('sha', 'version'):
        values = [getattr(pin, field) for pin in (target, *accepted)]
        if len(set(values)) != len(values):
            raise PolicyError(f'workflow: {field} repetido entre target e accepted')
    return Policy(target, accepted)


def from_fleet(config):
    if not isinstance(config, dict):
        raise PolicyError('O inventário da frota deve ser um objeto JSON')
    return load(config.get('workflow'))


def classify(policy, ref, now=None):
    """Classifica uma referência: target, accepted (no prazo), expired ou unknown."""
    if ref == policy.target.sha:
        return Classification(ref, 'target', None, 'ok', policy.target.version)
    for pin in policy.accepted:
        if ref == pin.sha:
            if utc(now) < pin.until:
                return Classification(ref, 'accepted', 'PIN_ACCEPTED', 'warning', pin.version, pin.until)
            return Classification(ref, 'expired', 'PIN_EXPIRED', 'failure', pin.version, pin.until)
    return Classification(ref, 'unknown', 'PIN_UNKNOWN', 'failure')


def _reason(job, result, policy):
    if result.status == 'accepted':
        return (f'{job} usa {result.version} ({result.ref[:12]}), aceita até {iso(result.until)}; '
                f'atualização disponível para {policy.target.version} ({policy.target.sha[:12]})')
    if result.status == 'expired':
        return f'{job} usa {result.version} ({result.ref[:12]}) com prazo vencido em {iso(result.until)}'
    return f'{job} usa referência divergente {result.ref}'


def check_refs(policy, refs, now=None):
    """Classifica as referências de um caller (job → ref) e devolve os achados estruturados."""
    findings = []
    for job, ref in refs.items():
        result = classify(policy, ref, now)
        if result.code:
            findings.append({'code': result.code, 'severity': result.severity, 'job': job, 'ref': ref,
                             'status': result.status, 'version': result.version,
                             'reason': _reason(job, result, policy)})
    if len(set(refs.values())) > 1:
        findings.append({'code': 'PIN_DIVERGENT', 'severity': 'failure', 'job': None,
                         'reason': 'Jobs com referências diferentes: ' + ', '.join(
                             f'{job}@{ref[:12]}' for job, ref in refs.items())})
    return findings
