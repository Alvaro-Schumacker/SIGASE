import { Alert, Button, Select, Text, TextInput } from '@mantine/core';
import { IconArrowDown, IconArrowUp, IconBold, IconList, IconPlus, IconRestore, IconUser, IconX } from '@tabler/icons-react';
import dayjs from 'dayjs';
import { useEffect, useMemo, useState } from 'react';
import { type DocumentRecord, nextNumber } from '../../data/documents';
import { useSaveDocument } from '../docs/editSession';
import { useUnitPersonnel } from '../../data/unit';
import { notifyError, notifyOk } from '../../lib/confirm';
import { nadaConstaRowHeight, nadaConstaRows, reqRank, reqRichName } from '../../print/legacy';
import { DocEditorShell, SideCard } from './DocEditorShell';
import { InlineInput, InlinePerson, InlineSelect, RowTool } from './Inline';
import { useDirty } from './useDirty';
import { BoldWordsPicker } from './bold';

interface Props {
  opened: boolean;
  onClose: () => void;
  existing: DocumentRecord | null;
  saved: DocumentRecord[];
}

type Profile = Record<string, string>;
const DEFAULT_ROWS: string[] = nadaConstaRows;
const MAX_ROWS = 40;
const YEARS = Array.from({ length: 8 }, (_, i) => String(new Date().getFullYear() - 3 + i));
const cell = { border: '1px solid #111', padding: '0 1mm', textAlign: 'center' as const, verticalAlign: 'middle' as const };

export function NadaConstaEditor({ opened, onClose, existing, saved }: Props) {
  const { data: roster = [] } = useUnitPersonnel();
  const save = useSaveDocument();
  const [personId, setPersonId] = useState('');
  const [profile, setProfile] = useState<Profile>({});
  const [rows, setRows] = useState<string[]>(DEFAULT_ROWS);
  const [f, setF] = useState({ number: '', issueDate: '', year: YEARS[3] });
  const [submitted, setSubmitted] = useState(false);
  const set = (patch: Partial<typeof f>) => setF((c) => ({ ...c, ...patch }));
  const last = useMemo(() => [...saved].filter((d) => d.id !== existing?.id).sort((a, b) => b.document_date.localeCompare(a.document_date))[0], [saved, existing]);

  useEffect(() => {
    if (!opened) return;
    const d = existing?.data || {};
    const issueDate = existing?.document_date || dayjs().format('YYYY-MM-DD');
    setSubmitted(false);
    setPersonId(d.personId ? String(d.personId) : '');
    setProfile(d.profile || {});
    // Um novo nada consta repete a lista de repartições do último salvo (ou a lista padrão).
    const lastRows = last?.data?.rows;
    setRows(Array.isArray(d.rows) && d.rows.length ? d.rows : Array.isArray(lastRows) && lastRows.length ? lastRows : DEFAULT_ROWS);
    setF({ number: existing?.bulletin_number || String(nextNumber(saved)).padStart(3, '0'), issueDate, year: String(d.year || dayjs(issueDate).year()) });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [opened, existing]);

  const dirty = useDirty(opened, !!f.number, { personId, profile, rows, f });
  const options = roster.map((p) => ({ value: String(p.id), label: `${reqRank(p)} · ${p.war_name} · ${p.full_name}` }));
  const pickPerson = (id: string | null) => {
    const p = roster.find((r) => String(r.id) === id);
    if (!p) return;
    setPersonId(String(p.id));
    setProfile({ rank: p.rank, war_name: p.war_name, full_name: p.full_name, military_number: p.military_number || '' });
  };

  const setRow = (i: number, v: string) => setRows((l) => l.map((x, k) => (k === i ? v : x)));
  const moveRow = (i: number, to: number) =>
    setRows((l) => {
      if (to < 0 || to >= l.length) return l;
      const next = [...l];
      [next[i], next[to]] = [next[to], next[i]];
      return next;
    });
  const addRow = (after: number) => setRows((l) => (l.length >= MAX_ROWS ? l : [...l.slice(0, after + 1), '', ...l.slice(after + 1)]));
  const removeRow = (i: number) => setRows((l) => (l.length <= 1 ? l : l.filter((_, k) => k !== i)));

  const rank = reqRank(profile);
  const errors = { person: !personId || !profile.full_name, number: !f.number.trim(), rows: !rows.some((r) => r.trim()) };
  const bad = (k: keyof typeof errors) => submitted && errors[k];

  const submit = () => {
    setSubmitted(true);
    if (Object.values(errors).some(Boolean)) return notifyError(new Error('Escolha o militar e mantenha ao menos uma repartição.'), 'Campos obrigatórios');
    const person = roster.find((r) => String(r.id) === personId);
    const snapshot = person ? { rank: person.rank, war_name: profile.war_name || person.war_name, full_name: person.full_name, military_number: person.military_number || '' } : profile;
    const content = { personId: Number(personId), profile: snapshot, year: f.year, rows: rows.map((r) => r.trim()).filter(Boolean) };
    save.mutate(
      { id: existing?.id, kind: 'nadaconsta', bulletin_number: f.number.trim(), document_date: f.issueDate, data: content },
      {
        onSuccess: () => {
          notifyOk(existing ? 'Nada consta atualizado.' : 'Nada consta salvo no arquivo.');
          onClose();
        },
        onError: (e) => notifyError(e),
      },
    );
  };

  const personBold = { full: profile.full_name || '', war: profile.war_name || '', onChange: (w: string) => setProfile((p) => ({ ...p, war_name: w })) };
  const nameHtml = profile.full_name ? reqRichName(profile.full_name, profile.war_name, true) : '';
  const rowHeight = `${nadaConstaRowHeight(rows.length)}mm`;

  const sidebar = (
    <>
      <SideCard title="Militar" icon={<IconUser size={16} />}>
        <Select size="xs" searchable placeholder="Buscar no efetivo" data={options} value={personId || null} onChange={pickPerson} comboboxProps={{ zIndex: 400 }} />
        <Text size="xs" c="dimmed">
          Posto/graduação e nome completo vêm da ficha do efetivo.
        </Text>
      </SideCard>
      {profile.full_name && (
        <SideCard title="Negrito do nome de guerra" icon={<IconBold size={16} />}>
          <BoldWordsPicker label="Militar" {...personBold} />
        </SideCard>
      )}
      <SideCard title="Repartições" icon={<IconList size={16} />}>
        <Text size="xs" c="dimmed">
          Clique no nome de uma repartição na folha para mudar o texto. Passe o mouse na linha para subir, descer, inserir ou remover. Um novo nada consta repete a lista do último salvo.
        </Text>
        <Button variant="light" size="xs" leftSection={<IconPlus size={14} />} disabled={rows.length >= MAX_ROWS} onClick={() => addRow(rows.length - 1)}>
          Adicionar repartição no fim
        </Button>
        <Button variant="subtle" size="xs" color="gray" leftSection={<IconRestore size={14} />} onClick={() => setRows(DEFAULT_ROWS)}>
          Voltar à lista padrão
        </Button>
        <Text size="xs" c={bad('rows') ? 'red' : 'dimmed'}>
          {rows.length} repartições{rows.length > 26 ? ' · as linhas ficam mais baixas para caber na folha' : ''}.
        </Text>
      </SideCard>
      <SideCard title="Arquivo" icon={<IconList size={16} />}>
        <TextInput size="xs" label="Número no arquivo" description="Só para organizar o arquivo; não sai na impressão." value={f.number} onChange={(e) => set({ number: e.currentTarget.value })} error={bad('number')} />
      </SideCard>
      <Alert variant="light" color="gray" p="xs">
        <Text size="xs">As colunas “Nada deve”, “Nome do responsável” e “Assinatura” e a data saem em branco, para preencher à mão.</Text>
      </Alert>
    </>
  );

  return (
    <DocEditorShell
      opened={opened}
      eyebrow="Documentos · Nada consta"
      title={`${existing ? 'Editar' : 'Novo'} nada consta${f.number ? ` · nº ${f.number}` : ''}`}
      dirty={dirty}
      saving={save.isPending}
      submitLabel={existing ? 'Salvar alterações' : 'Salvar nada consta'}
      onCancel={onClose}
      onSave={submit}
      sidebar={sidebar}
    >
      <div className="doc-sheet" style={{ lineHeight: 1.15 }}>
        <div className="req-head" style={{ fontSize: '10pt', lineHeight: 1.1 }}>
          <span>MINISTÉRIO DA DEFESA</span>
          <span style={{ fontSize: '9pt' }}>EXÉRCITO BRASILEIRO</span>
          <span>CMS - 6ª DE - 3ª BDA C MEC</span>
          <span>25º GRUPO DE ARTILHARIA DE CAMPANHA</span>
          <span>(C Art Cav/1831)</span>
          <span>GRUPO LEITE DE CASTRO</span>
          <span>3ª BATERIA DE OBUSES</span>
        </div>
        <p style={{ textAlign: 'center', fontWeight: 'bold', textDecoration: 'underline', margin: '5mm 0' }}>NADA CONSTA</p>
        <p style={{ margin: '0 0 0 7mm' }}>
          <b>NOME</b>: {rank} <InlinePerson html={nameHtml} options={options} onPick={pickPerson} invalid={bad('person')} bold={profile.full_name ? personBold : undefined} />
        </p>
        <p style={{ textIndent: '7mm', textAlign: 'justify', margin: 0 }}>O militar deverá passar pelas repartições abaixo para comprovar que nada deve. Este documento deve ser apresentado ao S/4 e ao Sr Sub Comandante a fim de permitir a liberação do militar.</p>
        <table style={{ width: '100%', borderCollapse: 'collapse', tableLayout: 'fixed' }}>
          <thead>
            <tr style={{ lineHeight: 1.05 }}>
              <th style={{ ...cell, width: '27%' }}>REPARTIÇÕES</th>
              <th style={cell}>
                NADA DEVE
                <br />
                <u>(C/A – S/A)</u>
              </th>
              <th style={cell}>
                NOME DO
                <br />
                RESPONSÁVEL
              </th>
              <th style={cell}>ASSINATURA</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r, i) => (
              <tr key={i} className="doc-tools-host" style={{ height: rowHeight }}>
                <th style={cell}>
                  <InlineInput value={r} onChange={(v) => setRow(i, v)} placeholder="repartição" bold style={{ textAlign: 'center' }} />
                </th>
                <td style={cell} />
                <td style={cell} />
                <td style={{ ...cell, position: 'relative' }}>
                  <div className="doc-row-tools">
                    <RowTool label="Subir" disabled={i === 0} onClick={() => moveRow(i, i - 1)}>
                      <IconArrowUp size={14} />
                    </RowTool>
                    <RowTool label="Descer" disabled={i === rows.length - 1} onClick={() => moveRow(i, i + 1)}>
                      <IconArrowDown size={14} />
                    </RowTool>
                    <RowTool label="Inserir repartição abaixo" color="sigase" disabled={rows.length >= MAX_ROWS} onClick={() => addRow(i)}>
                      <IconPlus size={14} />
                    </RowTool>
                    <RowTool label="Remover repartição" color="red" disabled={rows.length <= 1} onClick={() => removeRow(i)}>
                      <IconX size={14} />
                    </RowTool>
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        <p style={{ textIndent: '7mm', textAlign: 'justify', margin: 0 }}>Este documento é de responsabilidade do Cmt SU. O seu não cumprimento acarretará encargos do responsável.</p>
        <p style={{ textAlign: 'right', margin: '2mm 12mm 7mm 0' }}>
          Bagé, ___ de ________________ de <InlineSelect value={f.year} onChange={(x) => set({ year: x })} data={YEARS} />.
        </p>
        <table style={{ width: '100%', borderCollapse: 'collapse', tableLayout: 'fixed' }}>
          <tbody>
            <tr>
              {[0, 1, 2].map((k) => (
                <td key={k} style={{ border: '1px solid #111', verticalAlign: 'top', padding: '0.5mm 1mm', height: '20mm' }}>
                  <b>
                    <u>Visto:</u>
                  </b>
                </td>
              ))}
            </tr>
            <tr>
              {['– Cmt 3ª Bia O', '- S4', '– S Cmt'].map((t) => (
                <td key={t} style={{ border: '1px solid #111', textAlign: 'right', fontWeight: 'bold', padding: '1mm 3mm' }}>
                  {t}
                </td>
              ))}
            </tr>
          </tbody>
        </table>
      </div>
    </DocEditorShell>
  );
}
