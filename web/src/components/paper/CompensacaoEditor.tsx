import { Alert, Button, Group, SegmentedControl, Select, Switch, Text, TextInput } from '@mantine/core';
import { IconBold, IconBuildingBank, IconCalendar, IconCopy, IconUser } from '@tabler/icons-react';
import dayjs from 'dayjs';
import { type ReactNode, useEffect, useMemo, useState } from 'react';
import { type DocumentRecord, nextNumber, useDocuments } from '../../data/documents';
import { useSaveDocument } from '../docs/editSession';
import { useUnitPersonnel } from '../../data/unit';
import { notifyError, notifyOk } from '../../lib/confirm';
import { compFirstEnd, compLastStartYear, compLongDate, compNextFebEnd, compShortDate, compTimes, longDate, reqExtensionRows, reqRank, reqRichName } from '../../print/legacy';
import { DocEditorShell, SideCard } from './DocEditorShell';
import { InlineDate, InlineInput, InlinePerson, InlineSelect } from './Inline';
import { useDirty } from './useDirty';
import { BoldWordsPicker } from './bold';

interface Props {
  opened: boolean;
  onClose: () => void;
  existing: DocumentRecord | null;
  saved: DocumentRecord[];
}

type Profile = Record<string, string>;
type Payment = 'single' | 'installments';
const BRANCHES = ['Artilharia', 'Comunicações', 'Material Bélico', 'Intendência', 'Saúde', 'Infantaria', 'Cavalaria', 'Engenharia'];
/** Arma/serviço a partir do texto usado no requerimento de prorrogação ("da arma de artilharia" → "Artilharia"). */
const BRANCH_FROM_PRORROGACAO: Record<string, string> = {
  'da arma de artilharia': 'Artilharia',
  'da arma de comunicações': 'Comunicações',
  'do quadro de material bélico': 'Material Bélico',
  'do serviço de intendência': 'Intendência',
  'do serviço de saúde': 'Saúde',
};
const INSTALLMENTS = Array.from({ length: 11 }, (_, i) => String(i + 2));
const DEFAULT_COMMANDER = 'LEANDRO ANDRE PEDROSO DA SILVA - Ten Cel';
const esc = (s: string) => s.replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]!);
/** "NOME - Posto" com o primeiro nome e o posto em negrito, como na assinatura impressa. */
const commanderHtml = (value: string) => {
  const m = value.trim().match(/^(\S+)(.*?)(\s-\s)(.+)$/);
  return m ? `<b>${esc(m[1])}</b>${esc(m[2])}${esc(m[3])}<b>${esc(m[4])}</b>` : esc(value);
};
const profileOf = (p: Profile): Profile => ({
  rank: p.rank || '',
  war_name: p.war_name || '',
  full_name: p.full_name || '',
  military_number: p.military_number || '',
  military_id: p.military_id || '',
  cpf: p.cpf || '',
  prec_cp: p.prec_cp || '',
  father_name: p.father_name || '',
  mother_name: p.mother_name || '',
  address: p.address || '',
});
const bankName = (b: string) => (!b.trim() ? '' : /^banco\b/i.test(b.trim()) ? b.trim() : `Banco ${b.trim()}`);

export function CompensacaoEditor({ opened, onClose, existing, saved }: Props) {
  const { data: roster = [] } = useUnitPersonnel();
  const { data: prorrogacoes = [] } = useDocuments('prorrogacao');
  const save = useSaveDocument();
  const [personId, setPersonId] = useState('');
  const [profile, setProfile] = useState<Profile>({});
  const [f, setF] = useState({
    number: '',
    issueDate: '',
    city: 'Bagé',
    account: '',
    agency: '',
    bank: '',
    pracaDate: '',
    licenseDate: '',
    branch: BRANCHES[0],
    payment: 'single' as Payment,
    installments: '2',
    commanderName: DEFAULT_COMMANDER,
    commanderResponding: false,
  });
  const [submitted, setSubmitted] = useState(false);
  const set = (patch: Partial<typeof f>) => setF((c) => ({ ...c, ...patch }));
  const others = useMemo(() => [...saved].filter((d) => d.id !== existing?.id).sort((a, b) => b.document_date.localeCompare(a.document_date)), [saved, existing]);

  useEffect(() => {
    if (!opened) return;
    const d = existing?.data || {};
    const last = others[0]?.data || {};
    const issueDate = existing?.document_date || d.issueDate || dayjs().format('YYYY-MM-DD');
    setSubmitted(false);
    setPersonId(d.personId ? String(d.personId) : '');
    setProfile(d.profile || {});
    setF({
      number: existing?.bulletin_number || String(nextNumber(saved)).padStart(3, '0'),
      issueDate,
      city: d.city || 'Bagé',
      account: d.account || '',
      agency: d.agency || '',
      bank: d.bank || '',
      pracaDate: d.pracaDate || '',
      licenseDate: d.licenseDate || compNextFebEnd(issueDate),
      branch: d.branch || BRANCHES[0],
      payment: d.payment === 'installments' ? 'installments' : 'single',
      installments: String(d.installments || 2),
      commanderName: existing ? d.commanderName || '' : last.commanderName || DEFAULT_COMMANDER,
      commanderResponding: existing ? !!d.commanderResponding : !!last.commanderResponding,
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [opened, existing]);

  const dirty = useDirty(opened, !!f.number, { personId, profile, f });
  const options = roster.map((p) => ({ value: String(p.id), label: `${reqRank(p)} · ${p.war_name} · ${p.full_name}` }));

  /** Data de praça e arma/serviço do último requerimento de prorrogação do militar, se houver. */
  const fromProrrogacao = (id: string) => {
    const doc = [...prorrogacoes].filter((x) => String(x.data?.personId) === id && x.data?.pracaDate).sort((a, b) => b.document_date.localeCompare(a.document_date))[0];
    return doc ? { pracaDate: doc.data.pracaDate as string, branch: BRANCH_FROM_PRORROGACAO[doc.data.branch] } : null;
  };

  const pickPerson = (id: string | null) => {
    const p = roster.find((r) => String(r.id) === id);
    if (!p) return;
    setPersonId(String(p.id));
    setProfile(profileOf(p as unknown as Profile));
    const prev = fromProrrogacao(String(p.id));
    if (prev) set({ pracaDate: prev.pracaDate, ...(prev.branch ? { branch: prev.branch } : {}) });
  };

  /** Repete os dados bancários do último requerimento de compensação do mesmo militar. */
  const copyBank = () => {
    const last = others.find((d) => String(d.data?.personId) === personId && (d.data?.account || d.data?.bank));
    if (!last) return notifyError(new Error('Não há requerimento anterior deste militar com dados bancários.'), 'Nada para copiar');
    set({ account: last.data.account || '', agency: last.data.agency || '', bank: last.data.bank || '' });
    notifyOk('Dados bancários copiados. Confira com o militar.');
  };

  const rank = reqRank(profile);
  const name = profile.full_name ? reqRichName(profile.full_name, profile.war_name) : '';
  const dateText = f.issueDate ? longDate(f.issueDate, false) : '________________';
  const times = f.payment === 'installments' ? Number(f.installments) || 2 : 1;
  const firstEnd = compFirstEnd(f.pracaDate);
  const extensions = f.pracaDate && f.licenseDate ? reqExtensionRows(f.pracaDate, compLastStartYear(f.licenseDate)) : '';
  const errors = {
    person: !personId || !profile.full_name,
    issueDate: !f.issueDate,
    number: !f.number.trim(),
    praca: !f.pracaDate || (!!f.licenseDate && f.pracaDate >= f.licenseDate),
    license: !f.licenseDate,
    commander: !f.commanderName.trim(),
  };
  const bad = (k: keyof typeof errors) => submitted && errors[k];

  const submit = () => {
    setSubmitted(true);
    if (Object.values(errors).some(Boolean)) return notifyError(new Error('Preencha os campos destacados em vermelho (a data de praça deve ser anterior à do licenciamento).'), 'Campos obrigatórios');
    // Grava o retrato atual da ficha do efetivo (ou o já salvo, se a ficha não existir mais).
    const person = roster.find((r) => String(r.id) === personId);
    const snapshot = person ? { ...profileOf(person as unknown as Profile), war_name: profile.war_name || person.war_name } : profile;
    const content = {
      personId: Number(personId),
      profile: snapshot,
      issueDate: f.issueDate,
      city: f.city.trim() || 'Bagé',
      account: f.account.trim(),
      agency: f.agency.trim(),
      bank: f.bank.trim(),
      pracaDate: f.pracaDate,
      licenseDate: f.licenseDate,
      branch: f.branch,
      payment: f.payment,
      installments: f.payment === 'installments' ? Number(f.installments) || 2 : 1,
      commanderName: f.commanderName.trim(),
      commanderResponding: f.commanderResponding,
    };
    save.mutate(
      { id: existing?.id, kind: 'compensacao', bulletin_number: f.number.trim(), document_date: f.issueDate, data: content },
      {
        onSuccess: () => {
          notifyOk(existing ? 'Requerimento atualizado.' : 'Requerimento salvo no arquivo.');
          onClose();
        },
        onError: (e) => notifyError(e),
      },
    );
  };

  const head = (): ReactNode => (
    <div className="req-head" style={{ fontSize: '9pt' }}>
      <img src="/assets/documents/fatd-emblem.png" alt="" style={{ marginBottom: '2mm' }} />
      <span>MINISTÉRIO DA DEFESA</span>
      <span>EXÉRCITO BRASILEIRO</span>
      <span style={{ fontSize: '11pt' }}>CMS - 6ª DE - 3ª Bda C Mec</span>
      <span>25º GRUPO DE ARTILHARIA DE CAMPANHA</span>
      <span>(C Art Cav / 1831)</span>
      <span>GRUPO LEITE DE CASTRO</span>
    </div>
  );
  const personBold = { full: profile.full_name || '', war: profile.war_name || '', onChange: (w: string) => setProfile((p) => ({ ...p, war_name: w })) };
  const person = <InlinePerson html={name} options={options} onPick={pickPerson} invalid={bad('person')} bold={profile.full_name ? personBold : undefined} />;
  const v = (x: string | undefined) => x?.trim() || <span className="doc-ghost">não informado</span>;
  const filiation = profile.father_name && profile.mother_name ? `${profile.father_name} e de ${profile.mother_name}` : profile.father_name || profile.mother_name || '';
  const pracaInput = <InlineDate value={f.pracaDate || null} onChange={(x) => set({ pracaDate: x })} weekday={false} format={compLongDate} invalid={bad('praca')} placeholder="data de praça" />;
  const licenseInput = <InlineDate value={f.licenseDate || null} onChange={(x) => set({ licenseDate: x })} weekday={false} format={compLongDate} invalid={bad('license')} placeholder="licenciamento" />;
  const mark = (on: boolean, choose: Payment) => (
    <button type="button" className="comp-mark" onClick={() => set({ payment: choose })} title="Clique para escolher esta forma">
      ({on ? 'x' : '  '})
    </button>
  );
  const body = { textAlign: 'justify' as const, textIndent: '25mm', margin: '0 0 5mm' };

  const sidebar = (
    <>
      <SideCard title="Militar" icon={<IconUser size={16} />}>
        <Select size="xs" searchable placeholder="Buscar no efetivo" data={options} value={personId || null} onChange={pickPerson} comboboxProps={{ zIndex: 400 }} />
        <Text size="xs" c="dimmed">
          Identidade, CPF, PREC/CP, filiação e endereço vêm da ficha do efetivo. A data de praça vem do último requerimento de prorrogação dele, se houver.
        </Text>
      </SideCard>
      <SideCard title="Dados bancários" icon={<IconBuildingBank size={16} />}>
        <TextInput size="xs" label="Conta corrente" value={f.account} onChange={(e) => set({ account: e.currentTarget.value })} />
        <Group grow gap="xs">
          <TextInput size="xs" label="Agência" value={f.agency} onChange={(e) => set({ agency: e.currentTarget.value })} />
          <TextInput size="xs" label="Banco" placeholder="ex.: Banrisul" value={f.bank} onChange={(e) => set({ bank: e.currentTarget.value })} />
        </Group>
        <Button variant="light" size="xs" leftSection={<IconCopy size={14} />} disabled={!personId} onClick={copyBank}>
          Copiar do último requerimento dele
        </Button>
        <Text size="xs" c="dimmed">
          Os dados bancários ficam só neste documento, não vão para a ficha do efetivo.
        </Text>
      </SideCard>
      <SideCard title="Forma de recebimento" icon={<IconCalendar size={16} />}>
        <SegmentedControl
          size="xs"
          fullWidth
          value={f.payment}
          onChange={(x) => set({ payment: x as Payment })}
          data={[
            { value: 'single', label: 'Uma só vez' },
            { value: 'installments', label: 'Parcelas' },
          ]}
        />
        {f.payment === 'installments' && <Select size="xs" label="Número de parcelas" data={INSTALLMENTS} value={f.installments} onChange={(x) => x && set({ installments: x })} allowDeselect={false} comboboxProps={{ zIndex: 400 }} />}
        <TextInput size="xs" label="Número no arquivo" description="Só para organizar o arquivo; não sai na impressão." value={f.number} onChange={(e) => set({ number: e.currentTarget.value })} error={bad('number')} />
      </SideCard>
      {profile.full_name && (
        <SideCard title="Negrito do nome de guerra" icon={<IconBold size={16} />}>
          <BoldWordsPicker label="Militar" {...personBold} />
          <Text size="xs" c="dimmed">
            Ou selecione parte do nome na folha e aperte Ctrl+B.
          </Text>
        </SideCard>
      )}
      <Alert variant="light" color="gray" p="xs">
        <Text size="xs">Clique no nome do militar, nas datas, nos dados bancários ou nos “( )” da forma de recebimento direto na folha para alterar.</Text>
      </Alert>
    </>
  );

  return (
    <DocEditorShell
      opened={opened}
      eyebrow="Requerimentos · Compensação pecuniária"
      title={`${existing ? 'Editar' : 'Novo'} requerimento de compensação${f.number ? ` · nº ${f.number}` : ''}`}
      dirty={dirty}
      saving={save.isPending}
      submitLabel={existing ? 'Salvar alterações' : 'Salvar requerimento'}
      onCancel={onClose}
      onSave={submit}
      sidebar={sidebar}
    >
      {/* Página 1 — requerimento do militar */}
      <div className="doc-sheet" style={{ display: 'flex', flexDirection: 'column', lineHeight: 1.2 }}>
        {head()}
        <p style={{ textAlign: 'right', fontWeight: 'bold', margin: '14mm 8mm 9mm 0' }}>
          <InlineInput value={f.city} onChange={(x) => set({ city: x })} inlineWidth={6} bold />, <InlineDate value={f.issueDate || null} onChange={(x) => set({ issueDate: x })} weekday={false} invalid={bad('issueDate')} />.
        </p>
        <p style={{ margin: '0 0 10mm' }}>
          <b>Requerimento</b>
        </p>
        <p style={{ margin: 0 }}>
          <b>Do</b> {rank} {person}
        </p>
        <p style={{ margin: 0 }}>
          <b>Ao</b> Sr Ordenador de Despesas do 25º Grupo de Artilharia de Campanha.
        </p>
        <p style={{ margin: '9mm 0' }}>
          <b>Objeto:</b> Compensação pecuniária.
        </p>
        <p style={body}>
          1. Sr {person}, Identidade ({v(profile.military_id)}), CPF {v(profile.cpf)}, filho de {v(filiation)}, PREC/CP {v(profile.prec_cp)}, residente na {v(profile.address)}, possuindo C/C <InlineInput value={f.account} onChange={(x) => set({ account: x })} inlineWidth={12} placeholder="conta" />, Agência{' '}
          <InlineInput value={f.agency} onChange={(x) => set({ agency: x })} inlineWidth={5} placeholder="agência" />, Banco <InlineInput value={f.bank.replace(/^banco\s+/i, '')} onChange={(x) => set({ bank: x })} inlineWidth={9} placeholder="banco" />, o qual serviu no 25º Grupo de Artilharia de Campanha, no período de {pracaInput} a {licenseInput}, sendo licenciado em {f.licenseDate ? compLongDate(f.licenseDate) : '____'}, requer a V. Sa conceder Compensação Pecuniária, a Título de Benefício por ocasião de seu licenciamento.
        </p>
        <p style={body}>2. Tal solicitação encontra amparo legal na Lei Nr 7.963, de 21 de dezembro de 1989, regulamentada pelo decreto Nr 99.425, de 30 de julho de 1990.</p>
        <div style={{ marginLeft: '25mm' }}>
          <p style={{ margin: 0 }}>3. Desejo receber a Compensação Pecuniária da seguinte forma:</p>
          <p style={{ margin: 0, paddingLeft: '2mm' }}>{mark(f.payment === 'single', 'single')} em uma só vez.</p>
          <p style={{ margin: 0, paddingLeft: '2mm' }}>
            {mark(f.payment === 'installments', 'installments')} em (
            {f.payment === 'installments' ? <InlineSelect value={f.installments} onChange={(x) => set({ installments: x })} data={INSTALLMENTS.map((n) => ({ value: n, label: n.padStart(2, '0') }))} /> : '    '}) parcelas.
          </p>
          <p style={{ margin: '5mm 0 0' }}>4. É a primeira vez que requer.</p>
        </div>
        <div style={{ textAlign: 'center', marginTop: 'auto', marginBottom: '10mm' }} dangerouslySetInnerHTML={{ __html: profile.full_name ? reqRichName(profile.full_name, profile.war_name, true) : '<span class="doc-ghost">assinatura do militar</span>' }} />
      </div>

      {/* Página 2 — informação da Seção de Pessoal */}
      <div className="doc-sheet" style={{ lineHeight: 1.2 }}>
        {head()}
        <p style={{ margin: '14mm 0 0' }}>
          <b>Do</b> Chefe da Seção de Pessoal
        </p>
        <p style={{ margin: 0 }}>
          <b>Ao</b> Ordenador de Despesas do 25º Grupo de Artilharia de Campanha
        </p>
        <p style={{ margin: '9mm 0' }}>
          <b>Assunto</b>: Compensação pecuniária.
        </p>
        <div style={{ marginLeft: '20mm' }}>
          <p style={{ textAlign: 'justify', margin: '0 0 4mm' }}>
            1. Requerimento em que o {rank} {person}, pleiteia a compensação pecuniária a ser paga em {compTimes(times)}.
          </p>
          <h3 style={{ fontSize: '10pt', margin: 0 }}>2. INFORMAÇÃO</h3>
          <p style={{ margin: 0 }}>
            <u>a. Amparo do Requerente</u>
          </p>
          <p style={{ textAlign: 'justify', margin: '0 0 4mm' }}>Está amparado pela lei Nr 7963, de 21 de dezembro de 1989, abrangida pelo parágrafo 2º do art 1º da Lei Nr 8071, de 17 de julho de 1990.</p>
          <p style={{ textAlign: 'justify', textIndent: '3mm', margin: '0 0 3mm' }}>
            "Art 1º - O Oficial ou Praça, licenciado "ex ofício" por término de prorrogação de tempo de serviço, fará jus à compensação pecuniária equivalente a uma remuneração mensal por ano de efetivo serviço militar prestado, tomando-se como base de cálculo o valor da remuneração correspondente ao posto ou graduação, na data de pagamento da referida compensação.
          </p>
          <p style={{ margin: 0 }}>
            <u>b. Estudo Fundamentado</u>
          </p>
          <div>1) Dados Informativos do militar licenciado:</div>
          <div>Nome – {person};</div>
          <div>Identidade – {v(profile.military_id)};</div>
          <div>Prec/CP – {v(profile.prec_cp)};</div>
          <div>CPF – {v(profile.cpf)};</div>
          <div>Filiação; {v(filiation)};</div>
          <div>
            Banco/agência/conta corrente – {v(bankName(f.bank))}/{v(f.agency)}/{v(f.account)}
          </div>
          <div>Endereço – {v(profile.address)};</div>
          <div>Posto/Grad – {v(rank)};</div>
          <div>
            Arma/ serviço – <InlineSelect value={f.branch} onChange={(x) => set({ branch: x })} data={BRANCHES} />;
          </div>
          <div>Data de praça – {f.pracaDate ? compShortDate(f.pracaDate) : <span className="doc-ghost">escolha na folha 1</span>};</div>
          <div>Período e OM onde prestou serviço militar inicial (obrigatório):</div>
          <div>{f.pracaDate ? `${compShortDate(f.pracaDate)} a ${compShortDate(firstEnd)} – 25º GAC.` : <span className="doc-ghost">aparece ao escolher a data de praça</span>}</div>
        </div>
      </div>

      {/* Página 3 — continuação, parecer e assinatura do comandante */}
      <div className="doc-sheet" style={{ display: 'flex', flexDirection: 'column', lineHeight: 1.2 }}>
        <p style={{ margin: '0 0 6mm' }}>(Continuação da Informação da 3ª Bateria de Obuses, de {dateText}…………….... Fl 02)</p>
        <p style={{ margin: '0 0 4mm 25mm' }}>Prorrogações do tempo de serviço e OM onde serviu:</p>
        {extensions ? (
          <table className="req-ext" style={{ width: '55%', margin: '0 0 8mm 25mm', fontSize: '10pt' }}>
            <tbody dangerouslySetInnerHTML={{ __html: extensions }} />
          </table>
        ) : (
          <p className="doc-ghost doc-center">Escolha a data de praça e a de licenciamento para montar o quadro.</p>
        )}
        <p style={{ margin: 0 }}>2) Apreciação</p>
        <p style={{ textAlign: 'justify', textIndent: '25mm', margin: '0 0 10mm' }}>O requerente pleiteia a compensação pecuniária, havendo coerência entre o que solicita e o (s) dispositivo (s) citado (s) como amparo.</p>
        <h3 style={{ fontSize: '10pt', margin: '0 0 2mm 25mm' }}>3. PARECER</h3>
        <div className="req-lines" style={{ marginBottom: '16mm' }}>
          {[0, 1, 2, 3, 4].map((i) => (
            <div key={i} style={{ height: '7mm' }} />
          ))}
        </div>
        <p style={{ textAlign: 'justify', textIndent: '25mm', margin: 0 }}>4. O presente requerimento permaneceu __________ dia (s) nesta Seção, para fins de informação e encaminhamento.</p>
        <div className="doc-center" style={{ marginTop: 'auto', marginBottom: '30mm' }}>
          <div style={{ width: '75%', margin: '0 auto' }}>
            <InlineInput value={f.commanderName} onChange={(x) => set({ commanderName: x })} placeholder="NOME DO COMANDANTE - Posto" invalid={bad('commander')} />
          </div>
          {f.commanderName && <div className="doc-ghost" dangerouslySetInnerHTML={{ __html: `na impressão: ${commanderHtml(f.commanderName)}` }} />}
          <div>{f.commanderResponding ? 'Respondendo pelo ' : ''}Comandante do 25º Grupo de Artilharia de Campanha</div>
          <Group justify="center" mt={4}>
            <Switch size="xs" label={<span className="doc-ghost">respondendo</span>} checked={f.commanderResponding} onChange={(e) => set({ commanderResponding: e.currentTarget.checked })} />
          </Group>
        </div>
      </div>
    </DocEditorShell>
  );
}
