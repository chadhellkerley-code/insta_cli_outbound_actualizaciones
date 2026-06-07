export function normalizeCsvHeader(value = '') {
  return String(value).trim().toLowerCase();
}

function parseCsvMatrix(text = '') {
  const rows = [];
  let row = [];
  let cell = '';
  let inQuotes = false;

  for (let index = 0; index < text.length; index += 1) {
    const character = text[index];

    if (inQuotes) {
      if (character === '"') {
        if (text[index + 1] === '"') {
          cell += '"';
          index += 1;
        } else {
          inQuotes = false;
        }
      } else {
        cell += character;
      }

      continue;
    }

    if (character === '"') {
      inQuotes = true;
      continue;
    }

    if (character === ',') {
      row.push(cell);
      cell = '';
      continue;
    }

    if (character === '\n') {
      row.push(cell);
      rows.push(row);
      row = [];
      cell = '';
      continue;
    }

    if (character === '\r') {
      continue;
    }

    cell += character;
  }

  row.push(cell);
  rows.push(row);

  return rows.filter((currentRow) => currentRow.some((value) => String(value).trim()));
}

export function parseCsvDocument(text = '') {
  const matrix = parseCsvMatrix(text);

  if (!matrix.length) {
    return {
      headers: [],
      rows: [],
    };
  }

  const headers = matrix[0].map(normalizeCsvHeader);
  const rows = matrix
    .slice(1)
    .map((cells, index) => {
      const row = { rowNumber: index + 2 };

      headers.forEach((header, headerIndex) => {
        row[header] = String(cells[headerIndex] ?? '').trim();
      });

      return row;
    })
    .filter((row) =>
      Object.entries(row).some(([key, value]) => key !== 'rowNumber' && String(value).trim())
    );

  return { headers, rows };
}
