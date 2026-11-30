/**
 * Script para atualizar a planilha online automaticamente com o robô de indicação.
 * 
 * Como instalar no Google Sheets:
 * 1. Na sua planilha, clique em: Extensões > Apps Script
 * 2. Cole este código substituindo o que estiver lá.
 * 3. Clique em 'Salvar' (ícone de disquete).
 * 4. Clique em 'Implantar' (Deploy) > 'Nova implantação' (New deployment).
 * 5. Tipo: 'App da Web' (Web app).
 * 6. Configurações:
 *    - Executar como: Eu
 *    - Quem tem acesso: Qualquer pessoa (Anyone)
 * 7. Clique em 'Implantar', autorize o acesso com sua conta Google e copie a URL gerada (/exec).
 * 8. Cole essa URL no arquivo 'apps_script_url.txt' na pasta do robô.
 */

function doGet(e) {
  try {
    var sheet = SpreadsheetApp.getActiveSpreadsheet().getActiveSheet();
    var values = sheet.getDataRange().getValues();
    return ContentService.createTextOutput(JSON.stringify(values)).setMimeType(ContentService.MimeType.JSON);
  } catch (err) {
    return ContentService.createTextOutput(JSON.stringify({result: "error", message: err.toString()})).setMimeType(ContentService.MimeType.JSON);
  }
}

function normalizeCnpj(val) {
  var digits = (val || "").toString().replace(/\D/g, "");
  while (digits.length > 0 && digits.length < 14) {
    digits = "0" + digits;
  }
  return digits;
}

function doPost(e) {
  try {
    var data = JSON.parse(e.postData.contents);
    var targetCnpj = normalizeCnpj(data.cnpj);
    var status = data.status; // 'CADASTRADO', 'INDISPONIVEL' ou 'PROCESSANDO'
    var errorMessage = data.error_message || "";
    
    var sheet = SpreadsheetApp.getActiveSpreadsheet().getActiveSheet();
    var values = sheet.getDataRange().getValues();
    var headers = values[0];
    
    // Procura as colunas de CNPJ, Status e Obs/Erro
    var cnpjCol = -1;
    var statusCol = -1;
    var obsCol = -1;
    
    for (var j = 0; j < headers.length; j++) {
      var h = headers[j].toString().toLowerCase();
      if (h.indexOf("cnpj") !== -1) cnpjCol = j;
      if (h.indexOf("status") !== -1) statusCol = j;
      if (h.indexOf("obs") !== -1 || h.indexOf("erro") !== -1 || h.indexOf("motivo") !== -1) obsCol = j;
    }
    
    // Se a coluna de status não existir, cria na primeira coluna livre à direita
    if (statusCol === -1) {
      statusCol = headers.length;
      sheet.getRange(1, statusCol + 1).setValue("Status");
    }

    // Se a coluna de obs/erro não existir, cria logo após a coluna de status
    if (obsCol === -1) {
      obsCol = statusCol + 1;
      sheet.getRange(1, obsCol + 1).setValue("Obs / Erro");
    }
    
    // Procura a linha com o CNPJ correspondente
    for (var i = 1; i < values.length; i++) {
      var rowCnpj = normalizeCnpj(values[i][cnpjCol]);
      if (rowCnpj === targetCnpj) {
        sheet.getRange(i + 1, statusCol + 1).setValue(status);
        if (obsCol !== -1 && errorMessage) {
          sheet.getRange(i + 1, obsCol + 1).setValue(errorMessage);
        }
        break;
      }
    }
    
    return ContentService.createTextOutput(JSON.stringify({result: "success"})).setMimeType(ContentService.MimeType.JSON);
  } catch (err) {
    return ContentService.createTextOutput(JSON.stringify({result: "error", message: err.toString()})).setMimeType(ContentService.MimeType.JSON);
  }
}
